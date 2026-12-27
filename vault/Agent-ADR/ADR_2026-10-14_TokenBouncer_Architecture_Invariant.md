---
title: "TokenBouncer Architecture Invariant"
date: 2026-10-14
project: "TokenBouncer"
status: accepted
tags: [adr, tokenbouncer, architecture]
related: ['[[server.py]]', '[[cli_interceptor.py]]']
---

# ADR: TokenBouncer Architecture Invariant

### Context
Context snowball exhausts weekly token quotas in 1 hour.

### Decision
Use local CLI interceptor and AST scout to prune terminal outputs.

### Consequences & Invariants
Token consumption reduced by 85% without sacrificing model intelligence.
