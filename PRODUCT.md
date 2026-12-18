# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

FastAPI + Jinja2 + HTMX (user decision: all Python, lightweight, no JS build step).

## Users

Single user: the product owner. Exception-driven: he arrives from an ntfy ping, fixes or approves the flagged thing, and leaves. The frontend is a workbench for exceptions, not a place he browses.

## Product Purpose

Bank alert SMS forwarded from his phone (Tasker) become transactions in Securo, his finance app, without babysitting. Regex rules do the routine work; an LLM parses what rules miss and proposes new rules; the app tells him — via ntfy and this frontend — only when a human is needed: suggestion approvals, dead-lettered jobs, failures, token rotation. Success means the routine never reaches his eyes and exceptions are resolved in minutes.

## Positioning

Rules handle the routine, the LLM handles the new, and the human only approves. Neighboring tools pick at most two of those three; this product's mechanism is the handoff between all three, with every automated decision traceable to the rule or LLM that made it and the Securo row it produced.

## Operating Context

- Source: Android Tasker forwards `{api_key, sms_sender, sms}` to the public ingest endpoint.
- Writes go to Securo over its MCP server (manually rotated JWT, ~90 days).
- Notifications: apprise → local ntfy topic `securo-sms`; deep links land on this frontend.
- Deployment wiring (namespace, ingress, chart source) lives in the homelab repo, out of scope here.

## Capabilities and Constraints

- Pages: Needs-you home (suggestions inbox, dead letters, failures, token expiry), SMS browser with Securo delivery status, SMS rule manager, settings.
- No auth of its own for now; it sits behind the cluster reverse proxy.
- Regex rules validate on save (compile + complexity cap); LLM suggestions get the same check and need approval before going live.
- Terminology is fixed in GLOSSARY.md: SMS rule, Duplicate, Format variation, Unparsed SMS.
- Single user; no multi-tenant assumptions. Generic: no owner-specific hardcoding (banks, accounts, senders) — anyone forwarding SMS can use it.
- Visual direction: Triage variant of the design prototype chosen 2026-12-18 — dark mail-client split pane (exception queue left, detail with regex history test right, sticky approve bar). Prototype set: branch `prototype/frontend-designs`.
- Light and dark themes ship together: all colors are CSS custom properties with a dark and a light set; the OS preference is the default; a shell toggle (system/light/dark) stores the choice in localStorage and applies before first paint; the light set keeps the Triage layout and status colors tuned for WCAG AA.

## Evidence on Hand

- GLOSSARY.md and the wayfinder map (GitHub issues, ShadyF/securo-sms-parser) hold the settled decisions.
- No brand assets, no incumbent UI. Demo data in mockups must be synthetic and labeled as such; the repo is public and real SMS content never lands in it.

## Product Principles

- Exception-first: the home screen shows what needs him, nothing else leads.
- Traceability: every SMS shows which rule or the LLM parsed it and where it went in Securo.
- Rules are visible and editable, with suggestions as reviewable proposals.
- Lightweight and all-Python; no surface earns its weight unless it serves the job.