from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable


class ToolRisk(str, Enum):
    READ_ONLY = "READ_ONLY"
    LOCAL_REVERSIBLE = "LOCAL_REVERSIBLE"
    EXTERNAL_MUTATION = "EXTERNAL_MUTATION"
    EXTERNAL_COMMIT = "EXTERNAL_COMMIT"
    DESTRUCTIVE = "DESTRUCTIVE"
    PRIVILEGED = "PRIVILEGED"
    UNKNOWN = "UNKNOWN"


APPROVAL_REQUIRED_RISKS = frozenset({
    ToolRisk.EXTERNAL_MUTATION,
    ToolRisk.EXTERNAL_COMMIT,
    ToolRisk.DESTRUCTIVE,
    ToolRisk.PRIVILEGED,
    ToolRisk.UNKNOWN,
})

NO_BLIND_RETRY_RISKS = frozenset({
    ToolRisk.EXTERNAL_MUTATION,
    ToolRisk.EXTERNAL_COMMIT,
    ToolRisk.DESTRUCTIVE,
    ToolRisk.PRIVILEGED,
})


_MUTATING_PWSH_RE = re.compile(
    r"(?i)(?:^|[|;&\s])("
    r"remove-item|del\b|erase\b|rmdir|rd\b|rm\b|ri\b|"
    r"set-item|set-itemproperty|new-itemproperty|remove-itemproperty|clear-item|"
    r"new-item|copy-item|move-item|rename-item|set-content|add-content|out-file|"
    r"stop-process|kill\b|taskkill|"
    r"stop-service|start-service|restart-service|set-service|new-service|sc(?:\.exe)?\b|"
    r"schtasks|register-scheduledtask|unregister-scheduledtask|set-scheduledtask|"
    r"net\s+(?:user|localgroup|stop|start|share)|netsh\b|"
    r"set-netfirewall|new-netfirewall|disable-netadapter|enable-netadapter|"
    r"reg(?:\.exe)?\s+(?:add|delete|import|restore)|"
    r"format-|clear-|restart-computer|stop-computer|"
    r"invoke-expression|\biex\b|invoke-webrequest.*-method\s+(?:post|put|patch|delete)|"
    r"curl(?:\.exe)?\s+.*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--data|-d\b)|"
    r"chown|icacls|takeown|bcdedit|diskpart|attrib\b"
    r")|(?:>{1,2}|[;]|&&|\|\|)"
)

_SAFE_PWSH_HEAD_RE = re.compile(
    r"(?i)^\s*(?:get-date|get-location|pwd|whoami|hostname|get-uptime|"
    r"get-childitem|dir\b|ls\b|get-content|type\b|cat\b|get-process|ps\b|"
    r"get-service|get-ciminstance|get-wmiobject|get-netipaddress|ipconfig|"
    r"systeminfo|ver\b|where\.exe|get-scheduledtask|get-computerinfo)\b"
)

_UI_DANGEROUS_TARGET_RE = re.compile(
    r"(?i)\b(send|submit|pay|purchase|checkout|order|buy|confirm|delete|remove|erase|"
    r"uninstall|reset|wipe|format|shutdown|restart|close|discard|transfer|withdraw|publish|grant|allow|yes\s*\(admin\))\b"
)

_SENSITIVE_SEND_KEYS_RE = re.compile(
    r"(?i)(?:enter|return|alt\+f4|ctrl\+w|ctrl\+q|ctrl\+shift\+del|delete|del\b|win\+|powershell|cmd)"
)


def canonicalize_arguments(arguments: dict[str, Any] | None) -> tuple[str, str]:
    """Return (canonical_json, sha256_hex) for deterministic payload binding."""
    payload = arguments if isinstance(arguments, dict) else {}
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return canonical, digest


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    tool_id: str
    risk: ToolRisk
    requires_approval: bool
    blocked: bool = False
    allow_blind_retry: bool = True
    reason: str = ""
    approve_label: str = "Approve"
    cancel_label: str = "Cancel"


@dataclass(slots=True)
class ConfirmationPreview:
    title: str
    summary: str
    risk_level: str
    tool_id: str
    target_account: str = ""
    target_resource: str = ""
    fields: list[dict[str, str]] = field(default_factory=list)
    approve_label: str = "Approve"
    cancel_label: str = "Cancel"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PendingActionRecord:
    action_id: str
    approval_token: str
    session_id: str
    tool_id: str
    normalized_args: str
    args_hash: str
    target_account: str
    target_resource: str
    risk: ToolRisk
    preview: ConfirmationPreview
    idempotency_key: str
    created_at: float
    expires_at: float
    status: str = "pending"  # pending | executing | completed | rejected | expired | uncertain | failed
    result_summary: str = ""
    remote_id: str = ""


def _resolve_local_path_exists(raw_path: str) -> bool:
    if not raw_path or not str(raw_path).strip():
        return False
    p = str(raw_path).strip().lower()
    home = Path(os.environ.get("USERPROFILE", os.path.expanduser("~")))
    shortcut_map = {
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "documents": home / "Documents",
    }
    try:
        resolved = shortcut_map.get(p) or Path(os.path.expandvars(os.path.expanduser(raw_path))).resolve()
        return resolved.exists()
    except Exception:
        return True  # fail closed if path check cannot prove non-existence


class ToolPolicyRegistry:
    """
    Deterministic, server-side risk policy registry.
    Never relies solely on model claims or remote MCP annotations.
    Unknown or unclassified tools fail closed (blocked / rejected).
    """

    # Static exact classifications for core, files, knowledge, web, memory, productivity, system, desktop, and Google MCP.
    _STATIC_RULES: dict[str, tuple[ToolRisk, str]] = {
        # Router / internal utility
        "root": (ToolRisk.READ_ONLY, "Category menu navigation"),
        "root--chat": (ToolRisk.READ_ONLY, "Direct chat response"),
        "terminate": (ToolRisk.READ_ONLY, "Terminate tool loop"),
        "reset": (ToolRisk.READ_ONLY, "Reset tool navigation"),
        "basket--observation--get-chunk": (ToolRisk.READ_ONLY, "Read buffered observation chunk"),

        # Knowledge (Wikipedia)
        "root--knowledge": (ToolRisk.READ_ONLY, "Knowledge category"),
        "root--knowledge--wikipedia": (ToolRisk.READ_ONLY, "Wikipedia category"),
        "root--knowledge--wikipedia--search": (ToolRisk.READ_ONLY, "Read-only Wikipedia search"),
        "root--knowledge--wikipedia--summary": (ToolRisk.READ_ONLY, "Read-only Wikipedia summary"),
        "root--knowledge--wikipedia--page": (ToolRisk.READ_ONLY, "Read-only Wikipedia page"),

        # Web
        "root--web": (ToolRisk.READ_ONLY, "Web category"),
        "root--web--search": (ToolRisk.READ_ONLY, "Read-only DuckDuckGo search"),
        "root--web--fetch-webpage": (ToolRisk.READ_ONLY, "Read-only webpage text extraction"),
        "root--web--get-weather": (ToolRisk.READ_ONLY, "Read-only weather lookup"),

        # Files
        "root--files": (ToolRisk.READ_ONLY, "Files category"),
        "root--files--list-directory": (ToolRisk.READ_ONLY, "List directory entries"),
        "root--files--read-file": (ToolRisk.READ_ONLY, "Read local file"),
        "root--files--search-files": (ToolRisk.READ_ONLY, "Search local files"),
        "root--files--get-file-info": (ToolRisk.READ_ONLY, "Inspect file metadata"),
        "root--files--make-directory": (ToolRisk.LOCAL_REVERSIBLE, "Create empty directory"),
        "root--files--delete-file": (ToolRisk.DESTRUCTIVE, "Delete file or directory from disk"),

        # Productivity — Notes & Timers & Reminders
        "root--productivity": (ToolRisk.READ_ONLY, "Productivity category"),
        "root--productivity--notes": (ToolRisk.READ_ONLY, "Notes category"),
        "root--productivity--notes--read-note": (ToolRisk.READ_ONLY, "Read local note"),
        "root--productivity--notes--list-notes": (ToolRisk.READ_ONLY, "List local notes"),
        "root--productivity--notes--delete-note": (ToolRisk.DESTRUCTIVE, "Delete local Markdown note"),
        "root--productivity--timers": (ToolRisk.READ_ONLY, "Timers category"),
        "root--productivity--timers--list-timers": (ToolRisk.READ_ONLY, "List countdown timers"),
        "root--productivity--timers--set-timer": (ToolRisk.LOCAL_REVERSIBLE, "Start countdown timer"),
        "root--productivity--timers--cancel-timer": (ToolRisk.LOCAL_REVERSIBLE, "Cancel active countdown timer"),
        "root--productivity--reminders": (ToolRisk.READ_ONLY, "Reminders category"),
        "root--productivity--reminders--list-reminders": (ToolRisk.READ_ONLY, "List persistent reminders"),
        "root--productivity--reminders--create-reminder": (ToolRisk.LOCAL_REVERSIBLE, "Create persistent reminder"),
        "root--productivity--reminders--snooze-reminder": (ToolRisk.LOCAL_REVERSIBLE, "Snooze reminder"),
        "root--productivity--reminders--complete-reminder": (ToolRisk.LOCAL_REVERSIBLE, "Complete reminder"),
        "root--productivity--reminders--update-reminder": (ToolRisk.EXTERNAL_MUTATION, "Modify existing persistent reminder"),
        "root--productivity--reminders--cancel-reminder": (ToolRisk.DESTRUCTIVE, "Cancel/delete persistent reminder"),

        # Memory & Commands
        "root--memory": (ToolRisk.READ_ONLY, "Memory category"),
        "root--memory--get-all-memory": (ToolRisk.READ_ONLY, "Read saved memories"),
        "root--memory--get-all-commands": (ToolRisk.READ_ONLY, "Read saved behavioral commands"),
        "root--memory--add-memory": (ToolRisk.EXTERNAL_MUTATION, "Persist long-term memory record"),
        "root--memory--add-command": (ToolRisk.PRIVILEGED, "Persist behavioral system command"),
        "root--memory--delete-memory": (ToolRisk.DESTRUCTIVE, "Delete stored memory"),
        "root--memory--delete-all-memory": (ToolRisk.DESTRUCTIVE, "Delete ALL stored memories"),
        "root--memory--delete-command": (ToolRisk.DESTRUCTIVE, "Delete stored behavioral command"),
        "root--memory--delete-all-commands": (ToolRisk.DESTRUCTIVE, "Delete ALL stored behavioral commands"),

        # Windows System
        "root--system": (ToolRisk.READ_ONLY, "System category"),
        "root--system--apps": (ToolRisk.READ_ONLY, "Apps category"),
        "root--system--display": (ToolRisk.READ_ONLY, "Display category"),
        "root--system--network": (ToolRisk.READ_ONLY, "Network category"),
        "root--system--clipboard": (ToolRisk.READ_ONLY, "Clipboard category"),
        "root--system--media": (ToolRisk.READ_ONLY, "Media category"),
        "root--system--audio": (ToolRisk.READ_ONLY, "Audio category"),
        "root--system--notifications": (ToolRisk.READ_ONLY, "Notifications category"),
        "root--system--diagnostics": (ToolRisk.READ_ONLY, "Diagnostics category"),
        "root--system--apps--get-active-window": (ToolRisk.READ_ONLY, "Inspect active window"),
        "root--system--apps--list-open-windows": (ToolRisk.READ_ONLY, "List open windows"),
        "root--system--apps--launch-app": (ToolRisk.LOCAL_REVERSIBLE, "Launch desktop application"),
        "root--system--apps--kill-process": (ToolRisk.DESTRUCTIVE, "Terminate running process"),
        "root--system--display--take-screenshot": (ToolRisk.READ_ONLY, "Capture desktop screenshot"),
        "root--system--display--get-display-info": (ToolRisk.READ_ONLY, "Inspect display info"),
        "root--system--display--minimize-all": (ToolRisk.LOCAL_REVERSIBLE, "Minimize desktop windows"),
        "root--system--network--get-ip-info": (ToolRisk.READ_ONLY, "Inspect IP configuration"),
        "root--system--network--ping-host": (ToolRisk.READ_ONLY, "Ping host"),
        "root--system--network--check-internet": (ToolRisk.READ_ONLY, "Check internet connectivity"),
        "root--system--network--get-wifi-status": (ToolRisk.READ_ONLY, "Inspect Wi-Fi status"),
        "root--system--clipboard--get-clipboard": (ToolRisk.READ_ONLY, "Read Windows clipboard"),
        "root--system--clipboard--set-clipboard": (ToolRisk.LOCAL_REVERSIBLE, "Set Windows clipboard"),
        "root--system--clipboard--clear-clipboard": (ToolRisk.DESTRUCTIVE, "Clear Windows clipboard"),
        "root--system--media--toggle-playback": (ToolRisk.LOCAL_REVERSIBLE, "Toggle media playback"),
        "root--system--media--next-track": (ToolRisk.LOCAL_REVERSIBLE, "Next media track"),
        "root--system--media--previous-track": (ToolRisk.LOCAL_REVERSIBLE, "Previous media track"),
        "root--system--media--stop": (ToolRisk.LOCAL_REVERSIBLE, "Stop media playback"),
        "root--system--media--volume-up": (ToolRisk.LOCAL_REVERSIBLE, "Increase master volume"),
        "root--system--media--volume-down": (ToolRisk.LOCAL_REVERSIBLE, "Decrease master volume"),
        "root--system--media--set-volume": (ToolRisk.LOCAL_REVERSIBLE, "Set master volume"),
        "root--system--media--toggle-mute": (ToolRisk.LOCAL_REVERSIBLE, "Toggle master mute"),
        "root--system--audio--list-audio-devices": (ToolRisk.READ_ONLY, "List audio input/output endpoints"),
        "root--system--audio--get-audio-device-state": (ToolRisk.READ_ONLY, "Inspect audio device volume/mute"),
        "root--system--audio--get-default-input-device": (ToolRisk.READ_ONLY, "Get default input microphone"),
        "root--system--audio--get-default-output-device": (ToolRisk.READ_ONLY, "Get default output speaker"),
        "root--system--audio--set-default-input-device": (ToolRisk.LOCAL_REVERSIBLE, "Switch default input microphone"),
        "root--system--audio--set-default-output-device": (ToolRisk.LOCAL_REVERSIBLE, "Switch default output speaker"),
        "root--system--audio--set-microphone-mute": (ToolRisk.LOCAL_REVERSIBLE, "Mute/unmute default microphone"),
        "root--system--notifications--send-notification": (ToolRisk.LOCAL_REVERSIBLE, "Show Windows toast notification"),
        "root--system--get-os-info": (ToolRisk.READ_ONLY, "Read OS metadata"),
        "root--system--get-system-uptime": (ToolRisk.READ_ONLY, "Read system uptime"),
        "root--system--get-env-var": (ToolRisk.READ_ONLY, "Read environment variable"),
        "root--system--get-cpu-usage": (ToolRisk.READ_ONLY, "Read CPU utilization"),
        "root--system--get-cpu-temp": (ToolRisk.READ_ONLY, "Read CPU temperature"),
        "root--system--get-ram-usage": (ToolRisk.READ_ONLY, "Read RAM usage"),
        "root--system--get-gpu-stats": (ToolRisk.READ_ONLY, "Read GPU stats"),
        "root--system--get-battery-level": (ToolRisk.READ_ONLY, "Read battery percentage"),
        "root--system--get-disk-usage": (ToolRisk.READ_ONLY, "Read disk usage"),
        "root--system--get-datetime": (ToolRisk.READ_ONLY, "Read local date and time"),
        "root--system--get-running-processes": (ToolRisk.READ_ONLY, "List running processes"),
        "root--system--diagnostics--get-battery-health": (ToolRisk.READ_ONLY, "Read battery capacity and cycle health"),
        "root--system--diagnostics--get-storage-health": (ToolRisk.READ_ONLY, "Read physical disk health / SMART data"),
        "root--system--diagnostics--inspect-services": (ToolRisk.READ_ONLY, "Inspect Windows service statuses"),
        "root--system--diagnostics--inspect-scheduled-tasks": (ToolRisk.READ_ONLY, "Inspect Windows scheduled tasks"),
        "root--system--lock-workstation": (ToolRisk.PRIVILEGED, "Lock Windows workstation"),
        "root--system--sleep-system": (ToolRisk.PRIVILEGED, "Put Windows computer to sleep"),
        "root--system--restart-system": (ToolRisk.DESTRUCTIVE, "Restart Windows computer"),
        "root--system--shut-down-system": (ToolRisk.DESTRUCTIVE, "Shut down Windows computer"),
        "root--system--empty-recycle-bin": (ToolRisk.DESTRUCTIVE, "Permanently empty Windows Recycle Bin"),

        # Windows Native Desktop UI Automation (`root--desktop`)
        "root--desktop": (ToolRisk.READ_ONLY, "Desktop UI Automation category"),
        "root--desktop--get-ui-tree": (ToolRisk.READ_ONLY, "Read foreground UIA tree"),
        "root--desktop--find-ui-elements": (ToolRisk.READ_ONLY, "Find desktop UI elements"),
        "root--desktop--get-ui-element": (ToolRisk.READ_ONLY, "Inspect desktop UI element"),
        "root--desktop--take-window-screenshot": (ToolRisk.READ_ONLY, "Capture window screenshot"),
        "root--desktop--wait-for-element": (ToolRisk.READ_ONLY, "Wait for desktop UI element"),
        "root--desktop--focus-window": (ToolRisk.LOCAL_REVERSIBLE, "Focus desktop window"),
        "root--desktop--window-state": (ToolRisk.LOCAL_REVERSIBLE, "Minimize/maximize/restore window"),
        "root--desktop--move-resize-window": (ToolRisk.LOCAL_REVERSIBLE, "Move or resize window"),
        "root--desktop--scroll-window": (ToolRisk.LOCAL_REVERSIBLE, "Scroll desktop window or container"),
        "root--desktop--close-window": (ToolRisk.DESTRUCTIVE, "Close desktop application window"),

        # Browser RTSI reads & tab helpers (action risk gating also runs in extension)
        "root--browser": (ToolRisk.READ_ONLY, "Browser RTSI category"),
        "root--browser--bridge-status": (ToolRisk.READ_ONLY, "Check Chrome bridge connection"),
        "root--browser--list-tabs": (ToolRisk.READ_ONLY, "List browser tabs"),
        "root--browser--refresh-page": (ToolRisk.READ_ONLY, "Snapshot browser page"),
        "root--browser--find-in-page": (ToolRisk.READ_ONLY, "Search current browser page"),
        "root--browser--read-text": (ToolRisk.READ_ONLY, "Read text in browser tab"),
        "root--browser--take-screenshot": (ToolRisk.READ_ONLY, "Capture tab screenshot"),
        "root--browser--open-tab": (ToolRisk.LOCAL_REVERSIBLE, "Open website tab"),
        "root--browser--use-current-tab": (ToolRisk.LOCAL_REVERSIBLE, "Attach to active tab"),
        "root--browser--switch-tab": (ToolRisk.LOCAL_REVERSIBLE, "Switch active tab"),
        "root--browser--close-tab": (ToolRisk.LOCAL_REVERSIBLE, "Close controlled tab"),
        "root--browser--navigate": (ToolRisk.LOCAL_REVERSIBLE, "Navigate browser tab"),
        "root--browser--scroll": (ToolRisk.LOCAL_REVERSIBLE, "Scroll browser page"),
        "root--browser--hover": (ToolRisk.LOCAL_REVERSIBLE, "Hover browser element"),
        "root--browser--wait": (ToolRisk.READ_ONLY, "Wait for browser update"),
        "root--browser--record-comparison": (ToolRisk.READ_ONLY, "RTSI state comparison"),
        "root--browser--continue": (ToolRisk.READ_ONLY, "RTSI continue loop"),
        "root--browser--successful-termination": (ToolRisk.READ_ONLY, "RTSI complete"),
        "root--browser--unsuccessful-termination": (ToolRisk.READ_ONLY, "RTSI stop"),
        "root--browser--cross-question": (ToolRisk.READ_ONLY, "RTSI ask user"),
        "root--browser--click": (ToolRisk.LOCAL_REVERSIBLE, "RTSI click (gated by extension risk policy)"),
        "root--browser--type-text": (ToolRisk.LOCAL_REVERSIBLE, "RTSI type (gated by extension risk policy)"),
        "root--browser--press-key": (ToolRisk.LOCAL_REVERSIBLE, "RTSI key press (gated by extension risk policy)"),
        "root--browser--select-option": (ToolRisk.LOCAL_REVERSIBLE, "RTSI dropdown select"),
        "root--browser--set-checked": (ToolRisk.LOCAL_REVERSIBLE, "RTSI toggle check"),
        "root--browser--fill-form": (ToolRisk.LOCAL_REVERSIBLE, "RTSI fill form without submit"),

        # Google Workspace categories
        "root--google": (ToolRisk.READ_ONLY, "Google Workspace category"),
        "root--google--gmail": (ToolRisk.READ_ONLY, "Gmail category"),
        "root--google--calendar": (ToolRisk.READ_ONLY, "Google Calendar category"),
        "root--google--drive": (ToolRisk.READ_ONLY, "Google Drive category"),
        "root--google--tasks": (ToolRisk.READ_ONLY, "Google Tasks category"),
        "root--google--docs": (ToolRisk.READ_ONLY, "Google Docs category"),
        "root--google--sheets": (ToolRisk.READ_ONLY, "Google Sheets category"),
        "root--google--people": (ToolRisk.READ_ONLY, "Google People category (read-only)"),
    }

    # Explicit risk policy for official Google Workspace MCP remote tools
    _GOOGLE_TOOL_RULES: dict[str, tuple[ToolRisk, str, str]] = {
        # Gmail (https://gmailmcp.googleapis.com/mcp/v1)
        "root--google--gmail--list_drafts": (ToolRisk.READ_ONLY, "List Gmail drafts", "Approve"),
        "root--google--gmail--get_draft": (ToolRisk.READ_ONLY, "Read Gmail draft", "Approve"),
        "root--google--gmail--get_thread": (ToolRisk.READ_ONLY, "Read Gmail conversation thread", "Approve"),
        "root--google--gmail--get_message": (ToolRisk.READ_ONLY, "Read Gmail message", "Approve"),
        "root--google--gmail--search_threads": (ToolRisk.READ_ONLY, "Search Gmail messages/threads", "Approve"),
        "root--google--gmail--list_labels": (ToolRisk.READ_ONLY, "List Gmail labels", "Approve"),
        "root--google--gmail--list_filters": (ToolRisk.READ_ONLY, "List Gmail filters", "Approve"),
        "root--google--gmail--create_draft": (ToolRisk.EXTERNAL_MUTATION, "Create Gmail draft", "Approve & Save Draft"),
        "root--google--gmail--update_draft": (ToolRisk.EXTERNAL_MUTATION, "Update existing Gmail draft", "Approve & Update"),
        "root--google--gmail--send_message": (ToolRisk.EXTERNAL_COMMIT, "Send email via Gmail", "Approve & Send"),
        "root--google--gmail--reply": (ToolRisk.EXTERNAL_COMMIT, "Reply to email via Gmail", "Approve & Send Reply"),
        "root--google--gmail--forward": (ToolRisk.EXTERNAL_COMMIT, "Forward email via Gmail", "Approve & Forward"),
        "root--google--gmail--label_thread": (ToolRisk.EXTERNAL_MUTATION, "Apply labels to Gmail thread", "Approve"),
        "root--google--gmail--unlabel_thread": (ToolRisk.EXTERNAL_MUTATION, "Remove labels from Gmail thread", "Approve"),
        "root--google--gmail--label_message": (ToolRisk.EXTERNAL_MUTATION, "Apply labels to Gmail message", "Approve"),
        "root--google--gmail--update_message_labels": (ToolRisk.EXTERNAL_MUTATION, "Update Gmail message labels (archive/organize)", "Approve"),
        "root--google--gmail--unlabel_message": (ToolRisk.EXTERNAL_MUTATION, "Remove labels from Gmail message", "Approve"),
        "root--google--gmail--create_label": (ToolRisk.EXTERNAL_MUTATION, "Create Gmail label", "Approve"),
        "root--google--gmail--update_label": (ToolRisk.EXTERNAL_MUTATION, "Update Gmail label", "Approve"),
        "root--google--gmail--create_filter": (ToolRisk.EXTERNAL_MUTATION, "Create Gmail filter", "Approve"),
        "root--google--gmail--trash_thread": (ToolRisk.DESTRUCTIVE, "Move Gmail thread to Trash", "Approve & Trash"),
        "root--google--gmail--untrash_thread": (ToolRisk.EXTERNAL_MUTATION, "Restore Gmail thread from Trash", "Approve"),
        "root--google--gmail--trash_message": (ToolRisk.DESTRUCTIVE, "Move Gmail message to Trash", "Approve & Trash"),
        "root--google--gmail--untrash_message": (ToolRisk.EXTERNAL_MUTATION, "Restore Gmail message from Trash", "Approve"),
        "root--google--gmail--mark_thread_spam": (ToolRisk.DESTRUCTIVE, "Mark Gmail thread as spam", "Approve"),
        "root--google--gmail--unmark_thread_spam": (ToolRisk.EXTERNAL_MUTATION, "Unmark Gmail thread as spam", "Approve"),
        "root--google--gmail--mark_message_spam": (ToolRisk.DESTRUCTIVE, "Mark Gmail message as spam", "Approve"),
        "root--google--gmail--unmark_message_spam": (ToolRisk.EXTERNAL_MUTATION, "Unmark Gmail message as spam", "Approve"),
        "root--google--gmail--apply_sensitive_thread_label": (ToolRisk.DESTRUCTIVE, "Apply sensitive label action to thread", "Approve"),
        "root--google--gmail--apply_sensitive_message_label": (ToolRisk.DESTRUCTIVE, "Apply sensitive label action to message", "Approve"),

        # Calendar (https://calendarmcp.googleapis.com/mcp/v1)
        "root--google--calendar--list_calendars": (ToolRisk.READ_ONLY, "List Google calendars", "Approve"),
        "root--google--calendar--list_events": (ToolRisk.READ_ONLY, "List Calendar events", "Approve"),
        "root--google--calendar--get_event": (ToolRisk.READ_ONLY, "Read Calendar event details", "Approve"),
        "root--google--calendar--search_events": (ToolRisk.READ_ONLY, "Search Calendar events", "Approve"),
        "root--google--calendar--suggest_time": (ToolRisk.READ_ONLY, "Check Calendar availability/free-busy", "Approve"),
        "root--google--calendar--create_event": (ToolRisk.EXTERNAL_MUTATION, "Create Google Calendar event", "Approve & Create"),
        "root--google--calendar--update_event": (ToolRisk.EXTERNAL_MUTATION, "Update Google Calendar event", "Approve & Update"),
        "root--google--calendar--respond_to_event": (ToolRisk.EXTERNAL_COMMIT, "RSVP to Calendar event", "Approve & Respond"),
        "root--google--calendar--delete_event": (ToolRisk.DESTRUCTIVE, "Delete/cancel Calendar event", "Approve & Delete"),

        # Drive (https://drivemcp.googleapis.com/mcp/v1)
        "root--google--drive--search_files": (ToolRisk.READ_ONLY, "Search Drive files", "Approve"),
        "root--google--drive--list_recent_files": (ToolRisk.READ_ONLY, "List recent Drive files", "Approve"),
        "root--google--drive--get_file_metadata": (ToolRisk.READ_ONLY, "Read Drive file metadata", "Approve"),
        "root--google--drive--get_file_permissions": (ToolRisk.READ_ONLY, "Inspect Drive file permissions", "Approve"),
        "root--google--drive--list_shared_drives": (ToolRisk.READ_ONLY, "List shared drives", "Approve"),
        "root--google--drive--get_shared_drive_metadata": (ToolRisk.READ_ONLY, "Read shared drive metadata", "Approve"),
        "root--google--drive--list_file_revisions": (ToolRisk.READ_ONLY, "List Drive file revisions", "Approve"),
        "root--google--drive--read_file_content": (ToolRisk.READ_ONLY, "Read Drive file content", "Approve"),
        "root--google--drive--download_file_content": (ToolRisk.READ_ONLY, "Download/export Drive file content", "Approve"),
        "root--google--drive--create_file": (ToolRisk.EXTERNAL_MUTATION, "Create/upload Drive file or folder", "Approve & Create"),
        "root--google--drive--copy_file": (ToolRisk.EXTERNAL_MUTATION, "Copy Drive file", "Approve & Copy"),
        "root--google--drive--update_file": (ToolRisk.EXTERNAL_MUTATION, "Rename/move/update Drive file metadata", "Approve & Update"),
        "root--google--drive--upload_file_revision": (ToolRisk.DESTRUCTIVE, "Overwrite Drive file with new revision", "Approve & Overwrite"),
        "root--google--drive--add_comment_reply": (ToolRisk.EXTERNAL_COMMIT, "Reply to Drive comment thread", "Approve"),
        "root--google--drive--resolve_comment_thread": (ToolRisk.EXTERNAL_MUTATION, "Resolve/reopen Drive comment", "Approve"),
        "root--google--drive--share_file": (ToolRisk.EXTERNAL_COMMIT, "Share Drive file / grant access", "Approve & Share"),
        "root--google--drive--request_access": (ToolRisk.EXTERNAL_COMMIT, "Request Drive file access", "Approve"),
        "root--google--drive--trash_file": (ToolRisk.DESTRUCTIVE, "Move Drive file to Trash", "Approve & Trash"),
        "root--google--drive--delete_file": (ToolRisk.DESTRUCTIVE, "Permanently delete Drive file", "Approve & Delete"),

        # Tasks (https://tasksmcp.googleapis.com/mcp/v1)
        "root--google--tasks--list_task_lists": (ToolRisk.READ_ONLY, "List Google Task lists", "Approve"),
        "root--google--tasks--list_tasks": (ToolRisk.READ_ONLY, "List Google Tasks", "Approve"),
        "root--google--tasks--get_task": (ToolRisk.READ_ONLY, "Read Google Task details", "Approve"),
        "root--google--tasks--create_task": (ToolRisk.EXTERNAL_MUTATION, "Create Google Task", "Approve & Create"),
        "root--google--tasks--update_task": (ToolRisk.EXTERNAL_MUTATION, "Update Google Task", "Approve & Update"),
        "root--google--tasks--complete_task": (ToolRisk.EXTERNAL_MUTATION, "Mark Google Task completed", "Approve"),
        "root--google--tasks--uncomplete_task": (ToolRisk.EXTERNAL_MUTATION, "Reopen Google Task", "Approve"),
        "root--google--tasks--undelete_task": (ToolRisk.EXTERNAL_MUTATION, "Restore deleted Google Task", "Approve"),
        "root--google--tasks--delete_task": (ToolRisk.DESTRUCTIVE, "Delete Google Task", "Approve & Delete"),

        # Docs (https://docsmcp.googleapis.com/mcp/v1)
        "root--google--docs--read_doc": (ToolRisk.READ_ONLY, "Read Google Doc content", "Approve"),
        "root--google--docs--update_doc": (ToolRisk.EXTERNAL_MUTATION, "Edit Google Doc content", "Approve & Update"),
        "root--google--docs--create_doc": (ToolRisk.EXTERNAL_MUTATION, "Create Google Doc", "Approve & Create"),

        # Sheets (https://sheetsmcp.googleapis.com/mcp/v1)
        "root--google--sheets--get_values": (ToolRisk.READ_ONLY, "Read Google Sheet cell values", "Approve"),
        "root--google--sheets--get_spreadsheet": (ToolRisk.READ_ONLY, "Read Google Sheet metadata and ranges", "Approve"),
        "root--google--sheets--update_values": (ToolRisk.EXTERNAL_MUTATION, "Update Google Sheet cell values", "Approve & Update"),
        "root--google--sheets--update_formulas": (ToolRisk.EXTERNAL_MUTATION, "Update Google Sheet formulas", "Approve & Update"),
        "root--google--sheets--append_values": (ToolRisk.EXTERNAL_MUTATION, "Append rows to Google Sheet", "Approve & Append"),
        "root--google--sheets--update_spreadsheet": (ToolRisk.EXTERNAL_MUTATION, "Modify Google Sheet structure/formatting", "Approve & Modify"),
        "root--google--sheets--insert_dimension": (ToolRisk.EXTERNAL_MUTATION, "Insert rows/columns in Google Sheet", "Approve & Modify"),
        "root--google--sheets--copy_sheet_to_another_spreadsheet": (ToolRisk.EXTERNAL_MUTATION, "Copy sheet tab to another spreadsheet", "Approve"),
        "root--google--sheets--batch_clear_values": (ToolRisk.DESTRUCTIVE, "Clear cell ranges in Google Sheet", "Approve & Clear"),

        # People (https://people.googleapis.com/mcp/v1 — READ-ONLY ONLY)
        "root--google--people--get_user_profile": (ToolRisk.READ_ONLY, "Read authorized Google profile", "Approve"),
        "root--google--people--search_contacts": (ToolRisk.READ_ONLY, "Search personal Google contacts", "Approve"),
        "root--google--people--search_directory_people": (ToolRisk.READ_ONLY, "Search Workspace directory contacts", "Approve"),
    }

    def evaluate(
        self,
        *,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        args = arguments if isinstance(arguments, dict) else {}
        tid = str(tool_id or "").strip()
        if not tid:
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.UNKNOWN,
                requires_approval=True,
                blocked=True,
                reason="Missing tool identifier (fail closed).",
            )

        # Static lookup first
        if tid in self._STATIC_RULES:
            risk, reason = self._STATIC_RULES[tid]
            return PolicyDecision(
                tool_id=tid,
                risk=risk,
                requires_approval=risk in APPROVAL_REQUIRED_RISKS,
                allow_blind_retry=risk not in NO_BLIND_RETRY_RISKS,
                reason=reason,
            )

        if tid in self._GOOGLE_TOOL_RULES:
            risk, reason, approve_label = self._GOOGLE_TOOL_RULES[tid]
            return PolicyDecision(
                tool_id=tid,
                risk=risk,
                requires_approval=risk in APPROVAL_REQUIRED_RISKS,
                allow_blind_retry=risk not in NO_BLIND_RETRY_RISKS,
                reason=reason,
                approve_label=approve_label,
            )

        # Context-sensitive rules
        if tid == "root--system--run-command":
            cmd = str(args.get("command") or "").strip()
            if not cmd or _MUTATING_PWSH_RE.search(cmd) or not _SAFE_PWSH_HEAD_RE.match(cmd):
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.PRIVILEGED,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="PowerShell command could alter system state and requires explicit approval.",
                    approve_label="Approve & Run",
                )
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.READ_ONLY,
                requires_approval=False,
                allow_blind_retry=True,
                reason="Allowlisted read-only inspection PowerShell command.",
            )

        if tid == "root--web--http-request":
            method = str(args.get("method") or "GET").strip().upper()
            if method in ("GET", "HEAD"):
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.READ_ONLY,
                    requires_approval=False,
                    allow_blind_retry=True,
                    reason="Read-only HTTP request.",
                )
            if method in ("POST", "PUT", "PATCH"):
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.EXTERNAL_COMMIT,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason=f"Mutating HTTP {method} request requires explicit approval.",
                    approve_label=f"Approve {method}",
                )
            if method == "DELETE":
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.DESTRUCTIVE,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="HTTP DELETE request requires explicit approval.",
                    approve_label="Approve DELETE",
                )
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.UNKNOWN,
                requires_approval=True,
                blocked=True,
                reason=f"Unsupported HTTP method '{method}' (fail closed).",
            )

        if tid in ("root--files--write-file", "root--files--append-file", "root--files--copy-file", "root--files--move-file"):
            target_path = str(args.get("destination") or args.get("path") or "").strip()
            overwrite = bool(args.get("overwrite", False))
            exists = _resolve_local_path_exists(target_path)
            if tid == "root--files--write-file" or exists or overwrite:
                risk = ToolRisk.DESTRUCTIVE if (exists or overwrite) else ToolRisk.EXTERNAL_MUTATION
                return PolicyDecision(
                    tool_id=tid,
                    risk=risk,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="File creation, move, append, or overwrite requires confirmation.",
                    approve_label="Approve File Action",
                )
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.EXTERNAL_MUTATION,
                requires_approval=True,
                allow_blind_retry=False,
                reason="Filesystem mutation requires confirmation.",
                approve_label="Approve File Action",
            )

        if tid in ("root--productivity--notes--write-note", "root--productivity--notes--edit-note"):
            overwrite = bool(args.get("overwrite", False))
            op = str(args.get("operation") or "").strip().lower()
            if overwrite or tid == "root--productivity--notes--edit-note":
                risk = ToolRisk.DESTRUCTIVE if (overwrite or op == "replace") else ToolRisk.EXTERNAL_MUTATION
                return PolicyDecision(
                    tool_id=tid,
                    risk=risk,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="Modifying or overwriting an existing note requires confirmation.",
                    approve_label="Approve Note Change",
                )
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.LOCAL_REVERSIBLE,
                requires_approval=False,
                allow_blind_retry=True,
                reason="Create new local Markdown note.",
            )

        if tid in (
            "root--desktop--invoke-element",
            "root--desktop--set-element-value",
            "root--desktop--toggle-element",
            "root--desktop--select-element-option",
            "root--desktop--send-keys",
        ):
            hint = " ".join(str(args.get(k) or "") for k in ("element_name", "value", "keys", "option", "target_label"))
            if tid == "root--desktop--send-keys" and _SENSITIVE_SEND_KEYS_RE.search(str(args.get("keys") or "")):
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.EXTERNAL_COMMIT,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="Potentially consequential desktop keystroke/shortcut requires confirmation.",
                    approve_label="Approve Keys",
                )
            if _UI_DANGEROUS_TARGET_RE.search(hint) or tid == "root--desktop--invoke-element":
                # Conservative fail-safe: desktop invoke/consequential controls require confirmation unless explicitly harmless
                return PolicyDecision(
                    tool_id=tid,
                    risk=ToolRisk.EXTERNAL_MUTATION,
                    requires_approval=True,
                    allow_blind_retry=False,
                    reason="Desktop UI interaction with potential side effects requires confirmation.",
                    approve_label="Approve Desktop Action",
                )
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.EXTERNAL_MUTATION,
                requires_approval=True,
                allow_blind_retry=False,
                reason="Desktop UI state modification requires confirmation.",
                approve_label="Approve Desktop Action",
            )

        # Explicitly reject write-like tools under read-only People namespace or unknown namespaces
        if tid.startswith("root--google--people--"):
            return PolicyDecision(
                tool_id=tid,
                risk=ToolRisk.UNKNOWN,
                requires_approval=True,
                blocked=True,
                reason="Google People integration is strictly read-only.",
            )

        # Fail closed on ALL unknown or unclassified tools
        return PolicyDecision(
            tool_id=tid,
            risk=ToolRisk.UNKNOWN,
            requires_approval=True,
            blocked=True,
            allow_blind_retry=False,
            reason=f"Unclassified operation '{tid}' blocked by fail-closed policy.",
        )


def build_confirmation_preview(
    *,
    tool_id: str,
    arguments: dict[str, Any],
    decision: PolicyDecision,
    target_account: str = "",
) -> ConfirmationPreview:
    """Build exact, human-readable confirmation details showing real arguments—never vague prompts."""
    args = arguments or {}
    fields: list[dict[str, str]] = []
    title = decision.reason or f"Approve {tool_id}?"
    target_resource = ""

    def _add(label: str, val: Any, limit: int = 800) -> None:
        if val is None or val == "" or val == []:
            return
        if isinstance(val, (list, dict)):
            txt = json.dumps(val, ensure_ascii=False)
        else:
            txt = str(val)
        if len(txt) > limit:
            txt = txt[: limit - 3] + "..."
        fields.append({"label": label, "value": txt})

    if tool_id.startswith("root--google--gmail--"):
        op = tool_id.split("--")[-1]
        if op in ("send_message", "reply", "forward", "create_draft", "update_draft"):
            title = {
                "send_message": "Send email?",
                "reply": "Send email reply?",
                "forward": "Forward email?",
                "create_draft": "Create email draft?",
                "update_draft": "Update email draft?",
            }[op]
            to_val = args.get("to")
            target_resource = str(to_val or args.get("messageId") or args.get("draftId") or "")
            _add("Recipient", to_val)
            _add("CC", args.get("cc"))
            _add("BCC", args.get("bcc"))
            _add("Subject", args.get("subject"))
            _add("Body", args.get("body") or args.get("forwardText") or args.get("htmlBody"), limit=1800)
            _add("Reply-To ID", args.get("messageId") or args.get("replyToMessageId"))
            _add("Draft ID", args.get("draftId"))
        else:
            title = f"Gmail: {decision.reason}?"
            target_resource = str(args.get("threadId") or args.get("messageId") or args.get("labelId") or args.get("displayName") or "")
            for k in ("threadId", "messageId", "labelIds", "addLabelIds", "removeLabelIds", "displayName", "criteria"):
                _add(k, args.get(k))

    elif tool_id.startswith("root--google--calendar--"):
        op = tool_id.split("--")[-1]
        title = {
            "create_event": "Create Calendar event?",
            "update_event": "Update Calendar event?",
            "delete_event": "Delete Calendar event?",
            "respond_to_event": "Respond to Calendar event?",
        }.get(op, f"Calendar: {decision.reason}?")
        target_resource = str(args.get("eventId") or args.get("calendarId") or "primary")
        _add("Title", args.get("summary"))
        _add("Start", args.get("startTime"))
        _add("End", args.get("endTime"))
        _add("Timezone", args.get("timeZone"))
        _add("Calendar", args.get("calendarId") or "primary")
        _add("Attendees", args.get("attendeeEmails") or args.get("addedAttendeeEmails") or args.get("attendees"))
        _add("Location", args.get("location"))
        _add("Event ID", args.get("eventId"))
        _add("RSVP", args.get("responseStatus"))

    elif tool_id.startswith("root--google--drive--"):
        target_resource = str(args.get("fileId") or args.get("title") or "")
        title = f"Google Drive: {decision.reason}?"
        for k in ("title", "fileId", "parentId", "mimeType", "emailAddress", "role", "textContent"):
            _add(k, args.get(k), limit=600)

    elif tool_id.startswith("root--google--tasks--"):
        target_resource = str(args.get("taskId") or args.get("title") or "")
        title = f"Google Tasks: {decision.reason}?"
        for k in ("title", "taskListId", "taskId", "scheduledDate", "scheduledTime", "deadlineDate", "description"):
            _add(k, args.get(k))

    elif tool_id.startswith("root--google--docs--") or tool_id.startswith("root--google--sheets--"):
        target_resource = str(args.get("documentId") or args.get("spreadsheetId") or "")
        title = f"Google Workspace: {decision.reason}?"
        for k in ("documentId", "spreadsheetId", "range", "values", "formulas", "requests", "ranges"):
            _add(k, args.get(k), limit=900)

    elif tool_id.startswith("root--files--"):
        src = args.get("source") or args.get("path")
        dst = args.get("destination") or args.get("path")
        target_resource = str(dst or src or "")
        title = f"Filesystem: {decision.reason}?"
        _add("Source path", src)
        _add("Destination path", dst)
        _add("Will overwrite", "Yes" if (args.get("overwrite") or _resolve_local_path_exists(str(dst or ""))) else "No")
        _add("Content preview", args.get("content"), limit=500)

    elif tool_id == "root--system--run-command":
        target_resource = str(args.get("command") or "")[:120]
        title = "Run PowerShell command?"
        _add("Command", args.get("command"), limit=1000)
        _add("Working directory", args.get("cwd") or args.get("working_directory") or os.getcwd())
        _add("Expected effects", "Executes shell command with user privileges")
        _add("Privileges", "Current user (non-elevated)")

    elif tool_id.startswith("root--desktop--"):
        target_resource = str(args.get("ref_id") or args.get("ref") or args.get("window_title") or args.get("hwnd") or "")
        title = f"Desktop UI: {decision.reason}?"
        for k in ("window_title", "hwnd", "ref_id", "ref", "element_name", "value", "keys", "option_text", "option_ref_id", "target_state", "state"):
            _add(k, args.get(k))

    else:
        target_resource = str(args.get("path") or args.get("url") or args.get("note_name") or args.get("name_or_pid") or "")
        title = f"{decision.reason}?"
        for k, v in args.items():
            _add(k, v, limit=500)

    if target_account:
        _add("Account", target_account)

    summary_parts = [f"{f['label']}: {f['value']}" for f in fields[:4]]
    summary = " | ".join(summary_parts) if summary_parts else decision.reason

    return ConfirmationPreview(
        title=title,
        summary=summary,
        risk_level=decision.risk.value,
        tool_id=tool_id,
        target_account=target_account,
        target_resource=target_resource,
        fields=fields,
        approve_label=decision.approve_label,
        cancel_label=decision.cancel_label,
    )


class ActionApprovalGateway:
    """
    Central deterministic authorization and single-use action-confirmation engine.
    No LLM tool call may issue or consume approvals on its own behalf.
    """

    def __init__(self, policy_registry: ToolPolicyRegistry | None = None, default_ttl_s: float = 180.0) -> None:
        self.policy = policy_registry or ToolPolicyRegistry()
        self.default_ttl_s = float(default_ttl_s)
        self._lock = asyncio.Lock()
        self._pending: dict[str, PendingActionRecord] = {}
        self._uncertain_fingerprints: dict[str, PendingActionRecord] = {}

    def evaluate(
        self,
        *,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        return self.policy.evaluate(tool_id=tool_id, arguments=arguments)

    async def create_pending_action(
        self,
        *,
        session_id: str,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        target_account: str = "",
        ttl_s: float | None = None,
    ) -> PendingActionRecord:
        decision = self.evaluate(tool_id=tool_id, arguments=arguments)
        args = arguments if isinstance(arguments, dict) else {}
        canonical, args_hash = canonicalize_arguments(args)
        preview = build_confirmation_preview(
            tool_id=tool_id,
            arguments=args,
            decision=decision,
            target_account=target_account,
        )
        now = time.time()
        record = PendingActionRecord(
            action_id=f"act_{uuid.uuid4().hex[:16]}",
            approval_token=secrets.token_urlsafe(32),
            session_id=str(session_id or "default"),
            tool_id=tool_id,
            normalized_args=canonical,
            args_hash=args_hash,
            target_account=str(target_account or ""),
            target_resource=preview.target_resource,
            risk=decision.risk,
            preview=preview,
            idempotency_key=f"idem_{uuid.uuid4().hex}",
            created_at=now,
            expires_at=now + float(ttl_s or self.default_ttl_s),
        )
        async with self._lock:
            self._purge_expired_locked(now)
            self._pending[record.action_id] = record
        return record

    def _purge_expired_locked(self, now: float) -> None:
        for rec in self._pending.values():
            if rec.status == "pending" and now > rec.expires_at:
                rec.status = "expired"

    def _uncertainty_key(self, session_id: str, tool_id: str, args_hash: str, target_account: str) -> str:
        return f"{session_id}|{tool_id}|{args_hash}|{target_account}"

    async def verify_and_consume(
        self,
        *,
        action_id: str,
        approval_token: str,
        session_id: str,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        target_account: str = "",
        source_channel: str = "user_ui",
    ) -> tuple[bool, str, PendingActionRecord | None]:
        """
        Atomically verify binding & consume a single-use approval token.
        Rejects LLM-originated approval attempts, replays, expirations, and argument tampering.
        """
        if source_channel != "user_ui":
            return False, "Approvals must originate from explicit user UI confirmation.", None

        _, expected_hash = canonicalize_arguments(arguments)
        now = time.time()

        async with self._lock:
            self._purge_expired_locked(now)
            record = self._pending.get(action_id)
            if record is None:
                return False, "Unknown pending action.", None
            if record.status != "pending":
                return False, f"Approval token already {record.status} (single-use).", record
            if now > record.expires_at:
                record.status = "expired"
                return False, "Approval token expired. Please confirm again.", record
            if not hmac.compare_digest(record.approval_token, str(approval_token or "")):
                return False, "Invalid approval token.", record
            if record.session_id != str(session_id or "default"):
                return False, "Approval session binding mismatch.", record
            if record.tool_id != tool_id:
                return False, "Approval tool binding mismatch.", record
            if record.target_account != str(target_account or ""):
                return False, "Approval account binding mismatch.", record
            if record.args_hash != expected_hash:
                return False, "Action arguments changed after confirmation; approval invalidated.", record

            # Atomic consumption: no concurrent call can reuse this token.
            record.status = "executing"
            return True, "Approved", record

    async def mark_rejected(self, action_id: str, *, reason: str = "Declined by user") -> PendingActionRecord | None:
        async with self._lock:
            rec = self._pending.get(action_id)
            if rec is not None and rec.status == "pending":
                rec.status = "rejected"
                rec.result_summary = reason
            return rec

    async def mark_outcome(
        self,
        action_id: str,
        *,
        status: str,  # completed | uncertain | failed
        result_summary: str = "",
        remote_id: str = "",
    ) -> PendingActionRecord | None:
        async with self._lock:
            rec = self._pending.get(action_id)
            if rec is None:
                return None
            rec.status = status
            rec.result_summary = result_summary
            rec.remote_id = remote_id
            if status == "uncertain":
                ukey = self._uncertainty_key(rec.session_id, rec.tool_id, rec.args_hash, rec.target_account)
                self._uncertain_fingerprints[ukey] = rec
            return rec

    async def has_uncertain_outcome(
        self,
        *,
        session_id: str,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        target_account: str = "",
    ) -> PendingActionRecord | None:
        _, args_hash = canonicalize_arguments(arguments)
        ukey = self._uncertainty_key(str(session_id or "default"), tool_id, args_hash, str(target_account or ""))
        async with self._lock:
            return self._uncertain_fingerprints.get(ukey)

    async def execute_with_approval(
        self,
        *,
        tool_id: str,
        arguments: dict[str, Any] | None,
        session_id: str,
        target_account: str,
        executor: Callable[[dict[str, Any], str], Awaitable[dict[str, Any]]],
        approval_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | str | None]] | None = None,
    ) -> dict[str, Any]:
        """
        Enforce deterministic policy before calling `executor(args, idempotency_key)`.
        For mutating/destructive/external/unknown tools, creates an immutable pending action
        and requires verified user-UI token consumption before a single-shot execution.
        """
        args = arguments if isinstance(arguments, dict) else {}
        decision = self.evaluate(tool_id=tool_id, arguments=args)

        if decision.blocked:
            return {
                "success": False,
                "error": "policy_blocked",
                "message": decision.reason,
                "recoverable": False,
                "terminate": False,
            }

        if not decision.requires_approval:
            try:
                return await executor(args, "")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {
                    "success": False,
                    "error": "tool_execution_error",
                    "message": str(exc),
                    "recoverable": True,
                    "terminate": False,
                }

        # Refuse blind retry if a previous mutating attempt left an uncertain remote outcome
        prior_uncertain = await self.has_uncertain_outcome(
            session_id=session_id,
            tool_id=tool_id,
            arguments=args,
            target_account=target_account,
        )
        if prior_uncertain is not None:
            return {
                "success": False,
                "error": "uncertain_prior_execution",
                "message": (
                    f"Blocked automatic retry of `{tool_id}` because a previous attempt "
                    f"({prior_uncertain.action_id}) has an unverified/uncertain outcome. "
                    "Verify on the service before trying again."
                ),
                "action_id": prior_uncertain.action_id,
                "recoverable": False,
                "terminate": False,
            }

        if approval_handler is None:
            return {
                "success": False,
                "error": "confirmation_unavailable",
                "message": f"Execution of `{tool_id}` blocked: no interactive confirmation interface is available.",
                "recoverable": False,
                "terminate": False,
            }

        record = await self.create_pending_action(
            session_id=session_id,
            tool_id=tool_id,
            arguments=args,
            target_account=target_account,
        )

        # Build confirmation UI payload
        preview_dict = record.preview.to_dict()
        prompt_payload = {
            "kind": "confirmation",
            "action_id": record.action_id,
            "approval_token": record.approval_token,
            "question": record.preview.title,
            "preview": preview_dict,
            "timeout_s": int(self.default_ttl_s),
        }

        try:
            raw_reply = await asyncio.wait_for(approval_handler(prompt_payload), timeout=self.default_ttl_s + 5.0)
        except asyncio.TimeoutError:
            await self.mark_outcome(record.action_id, status="expired", result_summary="Confirmation timed out.")
            return {
                "success": False,
                "error": "approval_expired",
                "message": f"Confirmation for `{tool_id}` timed out before user approval.",
                "action_id": record.action_id,
                "recoverable": False,
                "terminate": False,
            }
        except asyncio.CancelledError:
            await self.mark_rejected(record.action_id, reason="Cancelled while awaiting user approval.")
            raise
        except Exception as exc:
            await self.mark_outcome(record.action_id, status="expired", result_summary=f"Confirmation UI failure: {exc}")
            return {
                "success": False,
                "error": "confirmation_unavailable",
                "message": f"Execution of `{tool_id}` blocked: confirmation interface failed ({exc}).",
                "action_id": record.action_id,
                "recoverable": False,
                "terminate": False,
            }

        # Extract decision and user-bound verification fields
        approved, supplied_action_id, supplied_token = _parse_approval_reply(raw_reply, record)
        if not approved:
            await self.mark_rejected(record.action_id, reason="User declined confirmation.")
            return {
                "success": False,
                "error": "user_declined",
                "message": f"User declined `{tool_id}`. Do NOT retry without user instruction.",
                "action_id": record.action_id,
                "recoverable": False,
                "terminate": False,
            }

        ok, err_reason, consumed = await self.verify_and_consume(
            action_id=supplied_action_id,
            approval_token=supplied_token,
            session_id=session_id,
            tool_id=tool_id,
            arguments=args,
            target_account=target_account,
            source_channel="user_ui",
        )
        if not ok or consumed is None:
            return {
                "success": False,
                "error": "approval_verification_failed",
                "message": f"Execution blocked: {err_reason}",
                "action_id": record.action_id,
                "recoverable": False,
                "terminate": False,
            }

        # Execute ONCE with atomic idempotency key; never blindly retry uncertain external/destructive operations
        try:
            result = await executor(args, consumed.idempotency_key)
        except asyncio.CancelledError:
            await self.mark_outcome(
                consumed.action_id,
                status="uncertain",
                result_summary="Execution cancelled in-flight; outcome uncertain.",
            )
            raise
        except Exception as exc:
            await self.mark_outcome(
                consumed.action_id,
                status="uncertain",
                result_summary=f"Execution error/timeout: {exc}",
            )
            return {
                "success": False,
                "error": "execution_uncertain",
                "message": (
                    f"`{tool_id}` failed or timed out after approval ({exc}). "
                    "Automatic retry is blocked to avoid duplicate side effects; verify state before retrying."
                ),
                "action_id": consumed.action_id,
                "recoverable": False,
                "terminate": False,
            }

        # Check tool-reported timeout/uncertainty
        if isinstance(result, dict):
            err_code = str(result.get("error") or "").lower()
            if "timeout" in err_code or result.get("uncertain"):
                await self.mark_outcome(
                    consumed.action_id,
                    status="uncertain",
                    result_summary=str(result.get("message") or err_code),
                )
                return {
                    **result,
                    "action_id": consumed.action_id,
                    "recoverable": False,
                }

        success = bool(result.get("success", True)) if isinstance(result, dict) else True
        await self.mark_outcome(
            consumed.action_id,
            status="completed" if success else "failed",
            result_summary=str((result or {}).get("message") or "")[:300] if isinstance(result, dict) else "",
        )
        if isinstance(result, dict):
            result.setdefault("action_id", consumed.action_id)
            result.setdefault("approval_verified", True)
        return result


def _parse_approval_reply(
    raw_reply: Any,
    record: PendingActionRecord,
) -> tuple[bool, str, str]:
    """
    Accept either structured UI dict `{decision, action_id, approval_token}` or
    legacy UI string `'yes'`/`'no'` dispatched exclusively by WebSocket `handle_await_user_answer`.
    """
    if isinstance(raw_reply, dict):
        decision_str = str(raw_reply.get("decision") or raw_reply.get("answer") or "").strip().lower()
        approved = decision_str in ("yes", "y", "approve", "approved", "confirm", "confirmed", "true", "1")
        action_id = str(raw_reply.get("action_id") or "")
        token = str(raw_reply.get("approval_token") or "")
        return approved, action_id, token

    if isinstance(raw_reply, str):
        ans = raw_reply.strip().lower()
        if ans in ("yes", "y", "approve", "approved", "confirm", "confirmed", "allow"):
            return True, record.action_id, record.approval_token
    return False, record.action_id, ""


_gateway_singleton: ActionApprovalGateway | None = None


def get_approval_gateway() -> ActionApprovalGateway:
    global _gateway_singleton
    if _gateway_singleton is None:
        _gateway_singleton = ActionApprovalGateway()
    return _gateway_singleton
