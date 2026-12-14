"""Stockist statement audit: walk AGM -> ZM -> RM -> team -> stockist on the
live portal, compare each uploaded statement with its stored extraction, and
keep an Excel tracker of PASS / FAIL / FIXED / DELETED.

Entry point: ``python scripts/stockist_audit.py --help``.
Playbook: ``docs/STOCKIST_AUDIT_PLAYBOOK.md``.
"""
