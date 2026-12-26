"""Settings, about, update, log viewer and export dialogs."""

import os

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
)

from core import net_interfaces, net_routing
from ui.dialogs import SettingsDialog
from ui.export_dialog import ExportDialog
from utils.helpers import get_icon, get_resource_path
from utils.style import setup_style


class SettingsDialogsMixin:
    """Settings, about, update, log viewer and export dialogs."""

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.store.settings, self)
        self._show_singleton_dialog(
            "app_settings", dlg, on_accepted=self._process_settings
        )

    def _process_settings(self, dlg: "SettingsDialog") -> None:
        old_ssl = self.store.settings.get("disable_ssl_verify", False)
        old_port = self.store.settings.get("aria2_port", 6800)
        old_host = self.store.settings.get("aria2_host", "http://localhost")
        old_secret = self.store.settings.get("aria2_secret", "")
        old_interfaces = (self.store.settings.get("multiple_interface") or "").strip()

        s = dlg.get_settings()
        self.store.settings.update(s)
        self.store.save()

        theme = self.store.settings.get("theme", "auto")
        setup_style(QApplication.instance(), theme)
        self._refresh_theme_icons()

        new_ssl = self.store.settings.get("disable_ssl_verify", False)
        new_port = self.store.settings.get("aria2_port", 6800)
        new_host = self.store.settings.get("aria2_host", "http://localhost")
        new_secret = self.store.settings.get("aria2_secret", "")
        new_interfaces = (self.store.settings.get("multiple_interface") or "").strip()

        needs_restart = (
            old_ssl != new_ssl
            or old_port != new_port
            or old_host != new_host
            or old_secret != new_secret
            # aria2 reads --multiple-interface once, at process start.
            or old_interfaces != new_interfaces
        )

        # Routing must follow the setting: without per-interface rules the
        # kernel sends every bound socket out of one default route.
        self._sync_multi_interface_routing(old_interfaces, new_interfaces)

        if needs_restart:

            reply = QMessageBox.information(
                self,
                "Restart Required",
                "Some settings (SSL, Port, Host, Secret, Network Interfaces) require "
                "restarting aria2.\n\n"
                "Please restart FelfelDM for changes to take effect.\n\n"
                "Do you want to restart now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )

            if reply == QMessageBox.StandardButton.Yes:
                self.quit_app()
                self.tray.showMessage(
                    "FelfelDM",
                    "aria2 restarted with new settings",
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )
            else:
                self.tray.showMessage(
                    "FelfelDM",
                    "⚠️ Some settings require restart.\nPlease restart FelfelDM later.",
                    QSystemTrayIcon.MessageIcon.Warning,
                    3000,
                )

        else:
            q = self._current_queue()
            has_queue_limit = q and q.speed_limit > 0

            if has_queue_limit:
                self.aria2.change_global_option({"max-overall-download-limit": "0"})
                print(f"⚡ [SpeedLimit] Queue limit wins over global")
                self._apply_queue_speed_limit(q)
            else:
                self._apply_global_speed_limit()

            if not self._apply_settings_to_aria2():
                self._restart_aria2()
            else:
                self.tray.showMessage(
                    "FelfelDM",
                    "Settings applied successfully",
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )

        self._refresh_table()

    def _show_tray_message(self, title: str, body: str, icon) -> None:
        tray = getattr(self, "tray", None)
        if tray is None:
            print(f"{title}: {body}")
            return
        try:
            tray.showMessage(title, body, icon, 8000)
        except Exception:
            pass

    def _sync_multi_interface_routing(self, old_spec: str, new_spec: str) -> None:
        """Add or remove the policy-routing rules that multi-interface needs.

        aria2 only binds sockets to the selected interfaces' addresses; the
        kernel still chooses the egress device from the routing table, so with
        two default routes every bound socket leaves through the lowest-metric
        one.  Per-interface tables plus ``ip rule`` entries fix that.  They
        need root, so they are created here with the user's explicit consent
        (through pkexec) and removed as soon as the setting changes.
        """
        applied = net_routing.load_state()

        # Interfaces cleared: remove whatever FelfelDM created.
        if not new_spec:
            if applied:
                ok, message = net_routing.clear_routing(applied)
                if not ok:
                    QMessageBox.warning(
                        self,
                        "Routing Not Removed",
                        "The multi-interface routing rules could not be "
                        f"removed:\n\n{message}",
                    )
            return

        usable = net_interfaces.resolve_spec(new_spec).usable
        plan = net_routing.build_plan(usable)
        changed = new_spec.strip() != old_spec.strip()

        # Nothing usable (or none with an IPv4 gateway): drop rules left from a
        # previous selection.  A single interface still needs its rule: it is
        # what forces traffic through it instead of the default route.
        if not usable or not plan.specs:
            if applied:
                net_routing.clear_routing(applied)
            if changed:
                self._report_skipped_interfaces(plan)
            return

        if net_routing.same_specs(applied, plan.specs) and net_routing.is_configured(
            plan.specs
        ):
            # Already set up for this selection; just explain anything that
            # could not be routed (only when the user actually changed it).
            if changed:
                self._report_skipped_interfaces(plan)
            return

        if not changed:
            # Unchanged setting: a missing configuration (for example after a
            # reboot) is reported once at startup, not on every unrelated save.
            return

        reply = QMessageBox.question(
            self,
            "Multi-Interface Routing",
            "aria2 will open connections on the selected interfaces, but Linux "
            "sends them all through one default route unless FelfelDM adds "
            "source-based routing rules.\n\n"
            "Add them now? You will be asked for your administrator password. "
            "FelfelDM only uses 'ip rule' and 'ip route', and removes them "
            "again when you clear or change this setting.\n\n"
            "Note: downloads on these interfaces will bypass any VPN. "
            "Interfaces without their own IPv4 default route (for example a "
            "VPN tunnel) cannot be aggregated and will be skipped.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._show_tray_message(
                "Multi-interface routing not set up",
                "All connections will use the system default route. Open "
                "Settings → Network Interfaces to set it up later.",
                QSystemTrayIcon.MessageIcon.Warning,
            )
            return

        # Addresses/gateways may have changed (DHCP): remove the old rules
        # before adding the new ones so no stale sources stay pinned.
        if applied and not net_routing.same_specs(applied, plan.specs):
            net_routing.clear_routing(applied)

        ok, message = net_routing.apply_routing(plan.specs)
        if not ok:
            QMessageBox.warning(
                self,
                "Routing Not Configured",
                "The routing rules could not be added:\n\n"
                f"{message}\n\nThe setting is saved; downloads keep using the "
                "system default route until the routing is set up.",
            )
            return

        problems = net_routing.verify_egress(plan.specs)
        if problems:
            QMessageBox.warning(
                self,
                "Routing Not Effective",
                "The rules were added, but traffic is still not leaving through "
                "the selected interfaces:\n\n"
                + "\n".join(f"• {problem}" for problem in problems)
                + "\n\nAnother tool (for example a VPN) may be intercepting "
                "this traffic.",
            )
            return

        self._report_skipped_interfaces(plan)

        self._show_tray_message(
            "Multi-interface routing ready",
            "Each selected interface now carries its own connections: "
            + net_routing.summarize(plan.specs),
            QSystemTrayIcon.MessageIcon.Information,
        )

    def _report_skipped_interfaces(self, plan) -> None:
        """Explain interfaces that got no routing rule, and why."""
        if not plan.problems:
            return

        active = net_routing.summarize(plan.specs) if plan.specs else "none"
        QMessageBox.information(
            self,
            "Some Interfaces Skipped",
            f"Routing rules are active for: {active}\n\n"
            "These selected interfaces were skipped:\n"
            + "\n".join(f"• {problem}" for problem in plan.problems)
            + "\n\naria2 still opens connections over them, but Linux sends "
            "that traffic through the system default route, so it will not be "
            "aggregated.",
        )

    def _show_about(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("About FelfelDM")
        dialog.setMinimumWidth(420)
        dialog.setModal(True)

        layout = QVBoxLayout(dialog)
        layout.setSpacing(12)
        layout.setContentsMargins(25, 25, 25, 20)

        icon_label = QLabel()
        icon_path = get_resource_path("logo/icon512.png")
        if os.path.exists(icon_path):
            pixmap = QPixmap(icon_path)
            if not pixmap.isNull():
                icon_label.setPixmap(
                    pixmap.scaled(80, 80, Qt.AspectRatioMode.KeepAspectRatio)
                )
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon_label)

        title = QLabel("<h1 style='color: #e74c3c;'>🌶️ FelfelDM</h1>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        desc = QLabel(
            "<p style='font-size: 14px;'>A modern download manager</p>"
            "<p style='font-size: 12px; color: #888;'>Built with PyQt6 and aria2</p>"
        )
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        layout.addSpacing(10)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)

        update_btn = QPushButton(get_icon("system-software-update"), "Update")
        update_btn.setMinimumWidth(160)
        update_btn.clicked.connect(lambda: (dialog.accept(), self._update()))

        close_btn = QPushButton("Close")
        close_btn.setMinimumWidth(100)
        close_btn.clicked.connect(dialog.accept)

        btn_layout.addStretch()
        btn_layout.addWidget(update_btn)
        btn_layout.addWidget(close_btn)
        btn_layout.addStretch()

        layout.addLayout(btn_layout)

        dialog.exec()

    def _update(self) -> None:
        """Open the update dialog to install the latest version."""
        key = "update_dialog"
        existing = self._open_dialogs.get(key)
        if existing is not None:
            try:
                if existing.isVisible():
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._open_dialogs.pop(key, None)

        from ui.update_dialog import UpdateDialog

        dlg = UpdateDialog(parent=self)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._open_dialogs[key] = dlg

        def _cleanup(*_):
            if self._open_dialogs.get(key) is dlg:
                self._open_dialogs.pop(key, None)

        dlg.finished.connect(_cleanup)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _show_log_viewer(self) -> None:
        from ui.log_viewer import LogViewerDialog

        key = "log_viewer"
        existing = self._open_dialogs.get(key)
        if existing is not None:
            try:
                if existing.isVisible():
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._open_dialogs.pop(key, None)

        dlg = LogViewerDialog(parent=self)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._open_dialogs[key] = dlg

        def _cleanup(*_):
            if self._open_dialogs.get(key) is dlg:
                self._open_dialogs.pop(key, None)

        dlg.finished.connect(_cleanup)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _export_downloads(self):
        """Open export dialog"""
        queues_with_downloads = [q for q in self.store.queues if q.downloads]
        if not queues_with_downloads:
            QMessageBox.information(self, "Export", "No downloads to export.")
            return

        dialog = ExportDialog(queues_with_downloads, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            data = dialog.get_data()
            success, message = self.export_manager.export_downloads(
                data["queue"], data["format"], data["path"], data["include_headers"]
            )

            if success:
                self.tray.showMessage(
                    "FelfelDM",
                    f"{message}",
                    QSystemTrayIcon.MessageIcon.Information,
                    3000,
                )
            else:
                QMessageBox.critical(self, "Export Failed", message)
