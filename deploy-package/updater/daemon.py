# -*- coding: utf-8 -*-
"""Relay Updater Daemon

Independent process that watches for update requests from Flask app.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

# Local imports
from updater.deploy import (
    UpdateRequest,
    execute_update,
    verify_environment,
)

logger = logging.getLogger("relay-updater")


class UpdaterDaemon:
    """Long-running daemon that processes update requests."""

    def __init__(self, config_dir: str, shared_dir: str):
        self.config_dir = Path(config_dir)
        self.shared_dir = Path(shared_dir)
        self.queue_file = self.shared_dir / "update-queue.json"
        self.lock_file = self.shared_dir / "updater.lock"
        self.running = True
        self.lock_fd = None

    def acquire_daemon_lock(self) -> bool:
        """Acquire exclusive lock (one daemon instance only)."""
        try:
            self.lock_fd = open(self.lock_file, "w")
            fcntl.flock(self.lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.lock_fd.write(str(os.getpid()))
            self.lock_fd.flush()
            return True
        except (IOError, OSError) as e:
            logger.error(f"Cannot acquire daemon lock: {e}")
            if self.lock_fd:
                self.lock_fd.close()
                self.lock_fd = None
            return False

    def release_daemon_lock(self):
        """Release daemon lock."""
        if self.lock_fd:
            try:
                fcntl.flock(self.lock_fd.fileno(), fcntl.LOCK_UN)
                self.lock_fd.close()
            except Exception:
                pass
            finally:
                self.lock_fd = None

    def read_queue(self) -> UpdateRequest | None:
        """Read pending update request from queue file with validation."""
        if not self.queue_file.exists():
            return None

        try:
            with open(self.queue_file, "r") as f:
                data = json.load(f)

            # Validate request structure
            if not isinstance(data, dict):
                logger.warning("Queue file is not a JSON object")
                return None

            # Get current version for downgrade check
            current_version = self._get_current_version()

            # SECURITY: Validate request (downgrade, replay, URL checks)
            from updater.queue import validate_queue_request
            is_valid, error = validate_queue_request(data, current_version)
            if not is_valid:
                logger.error(f"Queue request validation failed: {error}")
                return None

            # Build UpdateRequest with fixed restart command (security)
            return UpdateRequest(
                target_version=data["target_version"],
                download_url=data["download_url"],
                mode=data["mode"],
                restart_command="sudo systemctl restart relay-manager.service",  # FIXED
                auth_header=None,  # Never read from queue
                checksum=data.get("checksum"),
            )
        except (json.JSONDecodeError, ValueError, OSError) as e:
            logger.warning(f"Invalid queue file: {e}")
            return None

    def _get_current_version(self) -> str:
        """Read current deployed version."""
        try:
            version_file = Path("/opt/relay-manager/VERSION")
            if version_file.exists():
                return version_file.read_text().strip()
            return "v0.0.0"
        except Exception:
            return "v0.0.0"

    def clear_queue(self):
        """Remove processed request from queue."""
        try:
            if self.queue_file.exists():
                self.queue_file.unlink()
        except OSError as e:
            logger.error(f"Cannot clear queue: {e}")

    def handle_signal(self, signum, frame):
        """Handle shutdown signals gracefully."""
        logger.info(f"Received signal {signum}, shutting down...")
        self.running = False

    def run(self):
        """Main daemon loop."""
        logger.info("Relay Updater Daemon starting...")

        # Acquire exclusive lock
        if not self.acquire_daemon_lock():
            logger.error("Another updater instance is running. Exiting.")
            return 1

        # Setup signal handlers
        signal.signal(signal.SIGTERM, self.handle_signal)
        signal.signal(signal.SIGINT, self.handle_signal)

        logger.info("Daemon running, watching for update requests...")

        try:
            while self.running:
                request = self.read_queue()

                if request:
                    logger.info(f"Update request received: {request.target_version}")

                    try:
                        success = execute_update(
                            request=request,
                            config_dir=str(self.config_dir),
                            shared_dir=str(self.shared_dir),
                        )

                        if success:
                            logger.info("Update completed successfully")
                        else:
                            logger.error("Update failed")
                    except Exception as e:
                        logger.exception(f"Update execution failed: {e}")
                    finally:
                        self.clear_queue()

                # Poll every 2 seconds
                time.sleep(2)

        finally:
            self.release_daemon_lock()
            logger.info("Daemon stopped")

        return 0


def main():
    """Entry point for relay-updater daemon."""
    import argparse

    parser = argparse.ArgumentParser(description="Relay Manager Update Daemon")
    parser.add_argument("--config-dir", required=True, help="Config directory")
    parser.add_argument("--shared-dir", required=True, help="Shared runtime directory")
    parser.add_argument("--log-level", default="INFO", help="Logging level")

    args = parser.parse_args()

    # Setup logging
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
        ]
    )

    # Verify environment before starting
    try:
        verify_environment()
    except Exception as e:
        logger.critical(f"Environment verification failed: {e}")
        return 1

    daemon = UpdaterDaemon(
        config_dir=args.config_dir,
        shared_dir=args.shared_dir,
    )

    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
