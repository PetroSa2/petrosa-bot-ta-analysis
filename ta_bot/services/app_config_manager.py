"""
Application Configuration Manager.

Manages runtime configuration for the TA Bot application with:
- Data Manager persistence
- TTL-based caching for performance
- Full audit trail
- Configuration validation
"""

import asyncio
import logging
import time
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any

from ta_bot.config import missing_actionable_strategies
from ta_bot.models.app_config import AppConfig, AppConfigAudit
from ta_bot.services.app_config_validator import validate_app_config
from ta_bot.services.data_manager_config_client import (
    ConfigNotSavedError,
    DataManagerConfigClient,
)

logger = logging.getLogger(__name__)


class AppConfigManager:
    """
    Application configuration manager with dual persistence and caching.

    Configuration resolution uses the Data Manager gateway, with cached values
    and safe defaults when the gateway is unavailable.
    """

    def __init__(
        self,
        data_manager_client: DataManagerConfigClient,
        cache_ttl_seconds: int = 60,
    ):
        """
        Initialize application configuration manager.

        Args:
            data_manager_client: Required Data Manager client
            cache_ttl_seconds: Cache TTL in seconds (default: 60)
        """
        self.data_manager_client = data_manager_client
        self.cache_ttl_seconds = cache_ttl_seconds
        self.audit_history_limit = 1000

        # Cache: (config, timestamp)
        self._cache: tuple[dict[str, Any], float] | None = None

        # Newest config read from, or accepted by, Data Manager; used when a read fails
        self._last_good: dict[str, Any] | None = None

        # Background tasks
        self._cache_refresh_task: asyncio.Task | None = None
        self._running = False
        self._last_allowlist_report: tuple[tuple[str, str, str], ...] | None = None

    async def start(self) -> None:
        """Start the configuration manager and background tasks."""
        # Start cache refresh task
        self._running = True
        self._cache_refresh_task = asyncio.create_task(self._cache_refresh_loop())

        logger.info("Application configuration manager started")

    async def stop(self) -> None:
        """Stop the configuration manager and clean up."""
        self._running = False

        if self._cache_refresh_task:
            self._cache_refresh_task.cancel()
            try:
                await self._cache_refresh_task
            except asyncio.CancelledError:
                pass

        logger.info("Application configuration manager stopped")

    async def get_config(self, fresh: bool = False) -> dict[str, Any]:
        """
        Get application configuration.

        Checks the cache, then the Data Manager service. When that read gives no
        config, the last good config stays in force (source "last_good"). Without one,
        the defaults apply, and their empty strategy list runs no strategy.

        Args:
            fresh: Read Data Manager even when the cache is warm. Only a good read is
                cached, and the strategy allowlist is not reported.

        Returns:
            Dictionary containing:
                - enabled_strategies: List of enabled strategy IDs
                - symbols: List of trading symbols
                - candle_periods: List of timeframes
                - min_confidence: Minimum confidence threshold
                - max_confidence: Maximum confidence threshold
                - max_positions: Maximum concurrent positions
                - position_sizes: Available position sizes
                - version: Config version
                - source: Where config came from
                - created_at: When created
                - updated_at: When last updated
        """
        start_time = time.time()

        # Check cache first
        cached = None if fresh else self._get_from_cache()
        if cached:
            cached["cache_hit"] = True
            cached["load_time_ms"] = (time.time() - start_time) * 1000
            return cached

        # Try Data Manager Service (preferred)
        if self.data_manager_client:
            try:
                config_doc = await self.data_manager_client.get_app_config()
                if config_doc and config_doc.get("version", 0) > 0:
                    result = self._doc_to_config_result(config_doc, "data_manager")
                    self._last_good = result.copy()
                    if not fresh:
                        await self._report_missing_actionable_strategies(
                            result["enabled_strategies"]
                        )
                    self._set_cache(result)
                    result["cache_hit"] = False
                    result["load_time_ms"] = (time.time() - start_time) * 1000
                    return result
            except Exception as e:
                logger.warning(f"Data Manager service unavailable: {e}")

        if self._last_good:
            logger.warning(
                "Application configuration could not be read, keeping version %s",
                self._last_good["version"],
            )
            result = {**self._last_good, "source": "last_good"}
            if not fresh:
                self._set_cache(result)
            result["cache_hit"] = False
            result["load_time_ms"] = (time.time() - start_time) * 1000
            return result

        logger.error(
            "No application configuration read since start, no strategy runs until a "
            "read succeeds"
        )
        result = {
            "enabled_strategies": [],
            "symbols": [],
            "candle_periods": [],
            "min_confidence": 0.70,
            "max_confidence": 0.95,
            "max_positions": 10,
            "position_sizes": [100, 200, 500, 1000],
            "version": 0,
            "source": "default",
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "cache_hit": False,
            "load_time_ms": (time.time() - start_time) * 1000,
        }
        # Cache the fallback as well as successful database reads.  During an
        # upstream outage this prevents every analysis cycle from issuing the
        # same configuration request and hitting the rate limiter again.
        if not fresh:
            self._set_cache(result)
        return result

    async def _report_missing_actionable_strategies(
        self, enabled_strategies: list[str]
    ) -> None:
        """Report actionable strategies absent from the runtime allowlist once per change."""
        missing_strategies = missing_actionable_strategies(enabled_strategies)
        if not missing_strategies:
            self._last_allowlist_report = None
            return

        classifications: list[tuple[str, str, str]] = []
        for strategy_id in sorted(missing_strategies):
            try:
                entry = await self.data_manager_client.get_cio_pause_entry(strategy_id)
            except Exception:
                entry = None
            if (
                entry
                and entry.get("status")
                and not entry.get("resumed_at")
                and not entry.get("gave_up_at")
            ):
                reason = (
                    entry.get("pause_reason")
                    or entry.get("reason")
                    or entry.get("gave_up_reason")
                    or "CIO auto-resume pause"
                )
                classifications.append((strategy_id, "paused", str(reason)))
            else:
                classifications.append((strategy_id, "unexplained", ""))

        snapshot = tuple(classifications)
        if snapshot == self._last_allowlist_report:
            return
        self._last_allowlist_report = snapshot

        for strategy_id, classification, reason in classifications:
            if classification == "paused":
                logger.warning(
                    "Runtime strategy allowlist excludes CIO-paused strategy %s: %s",
                    strategy_id,
                    reason,
                )
            else:
                logger.error(
                    "Runtime strategy allowlist is missing unexplained actionable strategy: %s",
                    strategy_id,
                )

    async def set_config(
        self,
        config: dict[str, Any],
        changed_by: str,
        reason: str | None = None,
        validate_only: bool = False,
    ) -> tuple[bool, AppConfig | None, list[str]]:
        """
        Create or update application configuration.

        Persists through Data Manager:
        1. Validate configuration
        2. Write through Data Manager
        4. Create audit record
        5. Invalidate cache

        Args:
            config: New configuration values
            changed_by: Who is making the change
            reason: Optional reason for the change
            validate_only: If True, only validate without saving

        Returns:
            Tuple of (success, config, errors); errors are validation errors only

        Raises:
            ConfigNotSavedError: The values are valid but the save was not confirmed
        """
        # Validate configuration
        is_valid, errors = validate_app_config(config)
        if not is_valid:
            return False, None, errors

        if validate_only:
            return True, None, []

        # Get existing config for audit trail
        existing = await self.get_config()
        old_config = {
            k: v
            for k, v in existing.items()
            if k
            not in [
                "version",
                "source",
                "created_at",
                "updated_at",
                "cache_hit",
                "load_time_ms",
            ]
        }

        metadata = {
            "created_by": changed_by,
            "reason": reason,
            "updated_at": datetime.now(UTC).isoformat(),
        }

        config_id = None
        success = False

        # Try Data Manager Service (preferred)
        if self.data_manager_client:
            try:
                success = await self.data_manager_client.set_app_config(
                    config, changed_by, reason
                )
                if success:
                    config_id = "data_manager"
                    logger.info("Configuration updated via Data Manager service")
            except Exception as e:
                logger.error(f"Failed to update config via Data Manager: {e}")

        if not success:
            logger.warning("Data Manager unavailable; configuration was not persisted")

        if not success:
            # The save may have been stored, so the cached list may be out of date
            self._invalidate_cache()
            raise ConfigNotSavedError

        # Create audit record
        new_version = existing.get("version", 0) + 1
        action = "UPDATE" if existing.get("version", 0) > 0 else "CREATE"
        audit_data = {
            "config_id": config_id,
            "action": action,
            "old_config": old_config if action == "UPDATE" else None,
            "new_config": {
                **config,
                "version": new_version,
            },  # Include version in the snapshot
            "changed_by": changed_by,
            "reason": reason,
        }

        # Invalidate cache
        self._invalidate_cache()
        self._last_good = self._doc_to_config_result(
            {**config, "version": new_version}, "data_manager"
        )

        # Build response config
        app_config = AppConfig(
            id=config_id,
            enabled_strategies=config.get("enabled_strategies", []),
            symbols=config.get("symbols", []),
            candle_periods=config.get("candle_periods", []),
            min_confidence=config.get("min_confidence", 0.70),
            max_confidence=config.get("max_confidence", 0.95),
            max_positions=config.get("max_positions", 10),
            position_sizes=config.get("position_sizes", [100, 200, 500, 1000]),
            version=existing.get("version", 0) + 1,
            created_by=changed_by,
            metadata={"reason": reason} if reason else {},
        )

        logger.info(
            f"Application configuration {'updated' if action == 'UPDATE' else 'created'} by {changed_by}"
        )

        return True, app_config, []

    async def get_audit_history(self, limit: int = 100) -> list:
        """
        Get application configuration change history.

        Args:
            limit: Maximum number of records to return

        Returns:
            List of audit records (most recent first)
        """
        return await self.get_audit_trail(limit)

    async def get_previous_config(self) -> dict[str, Any] | None:
        """
        Get the immediately preceding configuration version.

        Returns:
            Dictionary of configuration values or None if no history exists
        """
        history = await self.get_audit_history(limit=2)
        if len(history) < 1:
            return None

        # The first entry is the current config (if last action was UPDATE/CREATE)
        latest = history[0]
        if latest.action == "UPDATE" and latest.old_config:
            return latest.old_config

        if len(history) >= 2:
            return history[1].new_config

        return None

    async def get_config_by_version(self, version: int) -> dict[str, Any] | None:
        """
        Get a specific configuration version from audit history.

        Args:
            version: Version number to find

        Returns:
            Dictionary of configuration values or None if not found
        """
        if version < 1:
            return None

        # Query history for a record where new_config.version == target_version
        history = await self.get_audit_trail(limit=self.audit_history_limit)
        for record in history:
            # We now persist version in new_config during set_config
            if record.new_config and record.new_config.get("version") == version:
                return record.new_config

        return None

    async def get_config_by_id(self, audit_id: str) -> dict[str, Any] | None:
        """
        Get a specific configuration from a specific audit record.

        Args:
            audit_id: Audit record unique identifier

        Returns:
            Dictionary of configuration values or None if not found
        """
        history = await self.get_audit_trail(limit=self.audit_history_limit)
        for record in history:
            if record.id == audit_id:
                return record.new_config

        return None

    async def rollback_config(
        self,
        changed_by: str,
        target_version: int | None = None,
        rollback_id: str | None = None,
        reason: str | None = None,
    ) -> tuple[bool, AppConfig | None, list[str]]:
        """
        Rollback application configuration to a previous version.

        Args:
            changed_by: Who is performing the rollback
            target_version: Optional specific version to rollback to
            rollback_id: Optional specific audit ID to rollback to
            reason: Optional reason for the rollback

        Returns:
            Tuple of (success, config, errors)
        """
        # 1. Determine configuration to restore
        config_to_restore = None

        if rollback_id:
            config_to_restore = await self.get_config_by_id(rollback_id)
            if not config_to_restore:
                return (
                    False,
                    None,
                    [f"Configuration with ID {rollback_id} not found in history"],
                )
        elif target_version is not None:
            if target_version < 1:
                return False, None, ["Invalid version number (must be >= 1)"]
            config_to_restore = await self.get_config_by_version(target_version)
            if not config_to_restore:
                # If not found in history, try Data Manager fallback if available
                if self.data_manager_client:
                    try:
                        success = await self.data_manager_client.rollback_app_config(
                            changed_by=changed_by,
                            target_version=target_version,
                            reason=reason,
                        )
                        if success:
                            self._invalidate_cache()
                            self._last_good = None
                            result = await self.get_config()
                            return True, AppConfig(**result), []
                    except Exception:
                        pass
                return (
                    False,
                    None,
                    [f"Configuration version {target_version} not found in history"],
                )
        else:
            # Default to previous
            config_to_restore = await self.get_previous_config()
            if not config_to_restore:
                # If no previous found in history, try Data Manager fallback
                if self.data_manager_client:
                    try:
                        success = await self.data_manager_client.rollback_app_config(
                            changed_by=changed_by, reason=reason
                        )
                        if success:
                            self._invalidate_cache()
                            self._last_good = None
                            result = await self.get_config()
                            return True, AppConfig(**result), []
                    except Exception:
                        pass
                return False, None, ["No previous configuration found to rollback to"]

        # 2. Perform rollback using set_config
        # This handles validation, audit record creation, and cache invalidation
        rollback_reason = (
            reason
            or f"Rollback to {'version ' + str(target_version) if target_version is not None else ('ID ' + rollback_id if rollback_id else 'previous')}"
        )

        try:
            return await self.set_config(
                config=config_to_restore,
                changed_by=changed_by,
                reason=rollback_reason,
            )
        except ConfigNotSavedError as e:
            return False, None, [str(e)]

    async def get_audit_trail(self, limit: int = 100) -> list:
        """
        Get application configuration change history.

        Args:
            limit: Maximum number of records to return

        Returns:
            List of audit records (most recent first)

        Data Manager stores every application config change with the before and after parameters
        (``app_config_audit``); serve that trail instead of an empty list (petrosa-cio#437).
        """
        if not self.data_manager_client:
            return []
        records = []
        for row in await self.data_manager_client.get_app_audit_trail(limit=limit):
            try:
                records.append(
                    AppConfigAudit(
                        id=str(row.get("_id") or row.get("id") or ""),
                        config_id=row.get("config_type"),
                        action=row.get("action", "UPDATE"),
                        old_config=row.get("old_parameters"),
                        new_config=row.get("new_parameters"),
                        changed_by=row["changed_by"],
                        changed_at=row["changed_at"],
                        reason=row.get("reason"),
                        metadata={"version": row.get("version")},
                    )
                )
            except Exception as e:  # one malformed row must not hide the rest
                logger.warning(f"Skipping malformed application audit record: {e}")
        return records

    async def refresh_cache(self) -> None:
        """Force refresh of cached configuration."""
        self._invalidate_cache()
        logger.info("Application configuration cache cleared")

    # -------------------------------------------------------------------------
    # Private Methods
    # -------------------------------------------------------------------------

    def _get_from_cache(self) -> dict[str, Any] | None:
        """Get configuration from cache if not expired."""
        if self._cache is None:
            return None

        config, timestamp = self._cache
        if time.time() - timestamp > self.cache_ttl_seconds:
            # Expired
            self._cache = None
            return None

        return config.copy()

    def _set_cache(self, config: dict[str, Any]) -> None:
        """Set configuration in cache."""
        self._cache = (config.copy(), time.time())

    def _invalidate_cache(self) -> None:
        """Invalidate cache."""
        self._cache = None

    def _doc_to_config_result(self, doc: dict[str, Any], source: str) -> dict[str, Any]:
        """Convert database document to config result."""
        return {
            "enabled_strategies": doc.get("enabled_strategies", []),
            "symbols": doc.get("symbols", []),
            "candle_periods": doc.get("candle_periods", []),
            "min_confidence": doc.get("min_confidence", 0.70),
            "max_confidence": doc.get("max_confidence", 0.95),
            "max_positions": doc.get("max_positions", 10),
            "position_sizes": doc.get("position_sizes", [100, 200, 500, 1000]),
            "version": doc.get("version", 1),
            "source": source,
            "created_at": (
                doc.get("created_at", datetime.now(UTC)).isoformat()
                if isinstance(doc.get("created_at"), datetime)
                else doc.get("created_at", datetime.now(UTC).isoformat())
            ),
            "updated_at": (
                doc.get("updated_at", datetime.now(UTC)).isoformat()
                if isinstance(doc.get("updated_at"), datetime)
                else doc.get("updated_at", datetime.now(UTC).isoformat())
            ),
        }

    async def _cache_refresh_loop(self) -> None:
        """Background task to periodically refresh cache."""
        while self._running:
            try:
                await asyncio.sleep(self.cache_ttl_seconds)
                # Cache entries auto-expire, no action needed
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in cache refresh loop: {e}")
