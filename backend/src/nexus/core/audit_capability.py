"""Issues the capability for TenantDatabase.audit_only() (tenant-less audit writes).

import-linter allows only ``nexus.modules.audit`` to import this module (approved 2026-11-21).
"""

from __future__ import annotations

from nexus.core.tenancy import AuditOnlyCapability, _issue_audit_capability


def issue_audit_capability() -> AuditOnlyCapability:
    return _issue_audit_capability()
