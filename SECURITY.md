# Security Policy

## Supported Versions

The NextPDF Python SDK follows semantic versioning. Security fixes land on
the current stable minor of the latest major; older minors receive fixes
only for critical (CVSS >= 9.0) vulnerabilities.

| Version | Status                                | Security fixes           |
|---------|---------------------------------------|--------------------------|
| 1.x     | :white_check_mark: Supported (current) | All severities           |
| < 1.0   | :x: Pre-release                       | None                     |

Supported Python versions track the `requires-python` field in
`pyproject.toml` (currently `>= 3.10`).

## Reporting a Vulnerability

**Please do NOT report security vulnerabilities through public GitHub issues,
discussions, social media, or chat channels.** Coordinated disclosure
protects users running unpatched versions.

Use one of the following private channels:

1. **GitHub Security Advisories** (preferred — encrypted at rest, audit log):
   open a report at
   <https://github.com/nextpdf-labs/nextpdf-python/security/advisories/new>.
2. **Email**: `security@nextpdf.dev`. Reporters who require end-to-end
   encryption SHOULD use the GitHub Security Advisory channel, which is
   encrypted at rest by GitHub.

Please include a description of the issue, the affected version(s), and a
minimal reproduction where possible.

## Response Timeline

| Stage                                 | Target          |
|---------------------------------------|-----------------|
| Acknowledge receipt                   | 48 hours        |
| Initial triage + severity assessment  | 5 business days |
| Patch development + private review    | 14 business days|
| Coordinated public disclosure         | At patch release|

The default coordinated-disclosure embargo is 90 days from triage
(negotiable by request), consistent with ISO/IEC 29147:2018 norms. CVE IDs,
when accepted, are issued via GitHub Security Advisories.
