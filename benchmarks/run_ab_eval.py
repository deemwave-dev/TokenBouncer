#!/usr/bin/env python3
"""
TokenBouncer v3 — Deterministic Trimmer Micro-Benchmark (Synthetic Worst-Case Logs)
===================================================================================
Reproducible, self-contained local micro-benchmark comparing raw synthetic worst-case
payloads against live TokenBouncer v3 trimmer functions (`scout_file`, `peek_target`,
`run_command_pruned`), explicitly accounting for fixed session overhead
(`RULES_TEMPLATE.md` + MCP tool schemas).

Important scope note:
- Runs 0 LLM calls (purely deterministic local output-size measurement).
- Does NOT prove end-to-end token savings against native `Grep`/`tail` workflows or
  real multi-turn agent trajectories; it measures deterministic trimmer compression
  on synthetic worst-case files and verbose logs.

Runs inside an isolated `tempfile.TemporaryDirectory()` with `TOKENBOUNCER_DIR`
and `TOKENBOUNCER_ROOT` pointed inside the temporary workspace so it never
pollutes the repository or `~/.tokenbouncer/`.

Usage:
    python benchmarks/run_ab_eval.py          # Run benchmark & write benchmarks/results_v3.md
    python benchmarks/run_ab_eval.py --json   # Also print machine-readable JSON to stdout
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_MD_PATH = REPO_ROOT / "benchmarks" / "results_v3.md"
RULES_TEMPLATE_PATH = REPO_ROOT / "tokenbouncer" / "RULES_TEMPLATE.md"
CORE_TOOL_NAMES = ("bouncer_run", "bouncer_scout", "bouncer_peek")

# Ensure local repo package is importable regardless of invocation cwd
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Token Counting (explicit method labeling — never hidden)
# ---------------------------------------------------------------------------

try:
    import tiktoken  # type: ignore[import-not-found]

    _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
    TOKENIZER_METHOD = "tiktoken (cl100k_base)"
except ImportError:
    _TIKTOKEN_ENC = None
    TOKENIZER_METHOD = "chars / 4 rounded (fallback; tiktoken not installed)"


def count_tokens(text: str) -> int:
    """Count tokens using tiktoken cl100k_base if available, else round(len(text) / 4)."""
    if not text:
        return 0
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(text))
    return round(len(text) / 4)


# ---------------------------------------------------------------------------
# Synthetic Realistic Fixtures (generated inside isolated temp workspace)
# ---------------------------------------------------------------------------

def _build_large_order_module() -> Tuple[str, int, int]:
    """
    Generate a realistic ~450-line Python module (`order_processor.py`) with a
    subtle pricing bug inside `calculate_net_invoice_total`, returning
    `(source_code, target_start_line, target_end_line)`.
    """
    lines: List[str] = [
        '"""',
        "Order Processing & Billing Engine (order_processor.py)",
        "Handles catalog validation, regional tax tables, promo code caps,",
        "inventory reservations, shipping tiers, and final invoice totals.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass, field",
        "from decimal import Decimal, ROUND_HALF_UP",
        "from enum import Enum",
        "from typing import Dict, Iterable, List, Optional, Tuple",
        "",
        "",
        "class CurrencyCode(str, Enum):",
        '    USD = "USD"',
        '    EUR = "EUR"',
        '    GBP = "GBP"',
        '    CAD = "CAD"',
        "",
        "",
        "class ShippingTier(str, Enum):",
        '    STANDARD = "standard"',
        '    EXPRESS = "express"',
        '    OVERNIGHT = "overnight"',
        "",
        "",
        "@dataclass(frozen=True)",
        "class LineItem:",
        "    sku: str",
        "    name: str",
        "    unit_price: Decimal",
        "    quantity: int",
        "    taxable: bool = True",
        "    weight_grams: int = 250",
        "    category: str = 'general'",
        "",
        "    def subtotal(self) -> Decimal:",
        "        if self.quantity < 0:",
        '            raise ValueError(f"Negative quantity for {self.sku}: {self.quantity}")',
        "        return (self.unit_price * Decimal(self.quantity)).quantize(",
        '            Decimal("0.01"), rounding=ROUND_HALF_UP',
        "        )",
        "",
        "",
        "@dataclass(frozen=True)",
        "class PromoCode:",
        "    code: str",
        "    percent_off: Decimal",
        "    max_discount: Decimal",
        "    min_order_subtotal: Decimal = Decimal('0.00')",
        "    eligible_categories: Tuple[str, ...] = ()",
        "",
        "",
        "@dataclass",
        "class ShippingQuote:",
        "    tier: ShippingTier",
        "    base_fee: Decimal",
        "    weight_surcharge: Decimal",
        "    estimated_days: int",
        "",
        "    @property",
        "    def total_fee(self) -> Decimal:",
        "        return (self.base_fee + self.weight_surcharge).quantize(",
        '            Decimal("0.01"), rounding=ROUND_HALF_UP',
        "        )",
        "",
        "",
        "@dataclass",
        "class InvoiceBreakdown:",
        "    order_id: str",
        "    currency: CurrencyCode",
        "    merchandise_subtotal: Decimal",
        "    discount_amount: Decimal",
        "    shipping_fee: Decimal",
        "    tax_amount: Decimal",
        "    net_total: Decimal",
        "    warnings: List[str] = field(default_factory=list)",
        "",
        "",
        "REGIONAL_TAX_RATES: Dict[str, Decimal] = {",
        '    "US-CA": Decimal("0.0825"),',
        '    "US-NY": Decimal("0.08875"),',
        '    "US-TX": Decimal("0.0625"),',
        '    "US-OR": Decimal("0.0000"),',
        '    "US-WA": Decimal("0.0650"),',
        '    "EU-DE": Decimal("0.1900"),',
        '    "EU-FR": Decimal("0.2000"),',
        '    "UK-LN": Decimal("0.2000"),',
        '    "CA-ON": Decimal("0.1300"),',
        "}",
        "",
        "",
        "SHIPPING_BASE_FEES: Dict[ShippingTier, Tuple[Decimal, int]] = {",
        '    ShippingTier.STANDARD: (Decimal("5.99"), 5),',
        '    ShippingTier.EXPRESS: (Decimal("14.99"), 2),',
        '    ShippingTier.OVERNIGHT: (Decimal("29.99"), 1),',
        "}",
        "",
        "",
        "def quantize_money(amount: Decimal) -> Decimal:",
        '    """Round a Decimal monetary value to 2 decimal places using half-up."""',
        '    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)',
        "",
        "",
        "def validate_line_items(items: Iterable[LineItem]) -> List[LineItem]:",
        '    """Ensure order contains at least one valid positive line item."""',
        "    validated: List[LineItem] = []",
        "    seen_skus: Dict[str, int] = {}",
        "    for item in items:",
        "        if not item.sku or not item.sku.strip():",
        '            raise ValueError("LineItem.sku must be a non-empty string")',
        "        if item.unit_price < Decimal('0.00'):",
        '            raise ValueError(f"LineItem {item.sku} has negative price")',
        "        if item.quantity <= 0:",
        '            raise ValueError(f"LineItem {item.sku} must have positive quantity")',
        "        seen_skus[item.sku] = seen_skus.get(item.sku, 0) + item.quantity",
        "        validated.append(item)",
        "    if not validated:",
        '        raise ValueError("Order must contain at least one line item")',
        "    return validated",
        "",
        "",
        "def lookup_tax_rate(region_code: str) -> Decimal:",
        '    """Return regional sales/VAT tax rate, defaulting to 0% for exempt regions."""',
        "    normalized = region_code.strip().upper()",
        "    if normalized in REGIONAL_TAX_RATES:",
        "        return REGIONAL_TAX_RATES[normalized]",
        '    if normalized.startswith("US-"):',
        '        return Decimal("0.0500")',
        '    return Decimal("0.0000")',
        "",
        "",
        "def compute_total_weight_grams(items: Iterable[LineItem]) -> int:",
        '    """Compute combined package weight in grams across all line items."""',
        "    total = 0",
        "    for item in items:",
        "        total += max(0, item.weight_grams) * item.quantity",
        "    return total",
        "",
        "",
        "def estimate_shipping(items: List[LineItem], tier: ShippingTier, subtotal: Decimal) -> ShippingQuote:",
        '    """Calculate base shipping fee plus weight surcharge, with free standard over $100."""',
        "    base_fee, est_days = SHIPPING_BASE_FEES[tier]",
        '    if tier == ShippingTier.STANDARD and subtotal >= Decimal("100.00"):',
        '        return ShippingQuote(tier=tier, base_fee=Decimal("0.00"), weight_surcharge=Decimal("0.00"), estimated_days=est_days)',
        "    total_weight = compute_total_weight_grams(items)",
        "    excess_kg = max(0, (total_weight - 2000 + 999) // 1000)",
        '    surcharge = quantize_money(Decimal(excess_kg) * Decimal("2.50"))',
        "    return ShippingQuote(",
        "        tier=tier,",
        "        base_fee=base_fee,",
        "        weight_surcharge=surcharge,",
        "        estimated_days=est_days,",
        "    )",
        "",
        "",
        "def compute_eligible_subtotal(items: List[LineItem], promo: PromoCode) -> Decimal:",
        '    """Sum line items eligible for a given promotional code."""',
        "    if not promo.eligible_categories:",
        "        return quantize_money(sum((item.subtotal() for item in items), Decimal('0.00')))",
        "    eligible = [item.subtotal() for item in items if item.category in promo.eligible_categories]",
        "    return quantize_money(sum(eligible, Decimal('0.00')))",
        "",
        "",
        "def evaluate_promo_discount(items: List[LineItem], promo: Optional[PromoCode]) -> Tuple[Decimal, List[str]]:",
        '    """Evaluate promo eligibility and compute capped discount amount."""',
        "    warnings: List[str] = []",
        "    if promo is None:",
        '        return Decimal("0.00"), warnings',
        "    full_subtotal = quantize_money(sum((item.subtotal() for item in items), Decimal('0.00')))",
        "    if full_subtotal < promo.min_order_subtotal:",
        '        warnings.append(f"Promo {promo.code} requires min subtotal {promo.min_order_subtotal}")',
        '        return Decimal("0.00"), warnings',
        "    eligible = compute_eligible_subtotal(items, promo)",
        "    if eligible <= Decimal('0.00'):",
        '        warnings.append(f"No items eligible for promo {promo.code}")',
        '        return Decimal("0.00"), warnings',
        '    raw_discount = quantize_money(eligible * (promo.percent_off / Decimal("100")))',
        "    capped = min(raw_discount, promo.max_discount)",
        "    return capped, warnings",
        "",
        "",
        "class InventoryLedger:",
        '    """In-memory stock reservation ledger for pre-checkout verification."""',
        "",
        "    def __init__(self, initial_stock: Optional[Dict[str, int]] = None) -> None:",
        "        self._stock: Dict[str, int] = dict(initial_stock or {})",
        "        self._reservations: Dict[str, Dict[str, int]] = {}",
        "",
        "    def available(self, sku: str) -> int:",
        "        on_hand = self._stock.get(sku, 0)",
        "        reserved = sum(res.get(sku, 0) for res in self._reservations.values())",
        "        return max(0, on_hand - reserved)",
        "",
        "    def reserve(self, order_id: str, items: List[LineItem]) -> None:",
        "        for item in items:",
        "            if self.available(item.sku) < item.quantity:",
        '                raise RuntimeError(f"Insufficient stock for SKU {item.sku}")',
        "        self._reservations[order_id] = {item.sku: item.quantity for item in items}",
        "",
        "    def release(self, order_id: str) -> bool:",
        "        return self._reservations.pop(order_id, None) is not None",
        "",
        "    def commit(self, order_id: str) -> None:",
        "        reserved = self._reservations.pop(order_id, None)",
        "        if reserved is None:",
        '            raise KeyError(f"Unknown reservation: {order_id}")',
        "        for sku, qty in reserved.items():",
        "            self._stock[sku] = max(0, self._stock.get(sku, 0) - qty)",
        "",
    ]

    # Add realistic domain helpers to reach ~310 lines before the target buggy function
    helper_specs = [
        ("normalize_sku", "Strip whitespace and uppercase SKU codes for consistent lookup."),
        ("split_bundle_items", "Expand bundle SKUs into component line items when configured."),
        ("filter_taxable_items", "Return only line items subject to regional sales tax."),
        ("compute_taxable_base", "Calculate taxable subtotal after proportional discount allocation."),
        ("apply_loyalty_credits", "Clamp loyalty credit redemption to remaining payable balance."),
        ("check_fraud_thresholds", "Flag unusually high-value overnight orders for manual review."),
        ("classify_fulfillment_zone", "Map destination region code to nearest warehouse hub."),
    ]
    for fn_name, doc in helper_specs:
        lines.extend([
            f"def {fn_name}(items: List[LineItem], region_code: str = 'US-CA') -> Dict[str, Any]:",
            f'    """{doc}"""',
            "    total_qty = sum(i.quantity for i in items)",
            "    taxable_sum = sum((i.subtotal() for i in items if i.taxable), Decimal('0.00'))",
            "    non_taxable_sum = sum((i.subtotal() for i in items if not i.taxable), Decimal('0.00'))",
            "    normalized_region = region_code.strip().upper()",
            "    return {",
            f'        "stage": "{fn_name}",',
            '        "region": normalized_region,',
            '        "item_count": len(items),',
            '        "total_quantity": total_qty,',
            '        "taxable_subtotal": quantize_money(taxable_sum),',
            '        "non_taxable_subtotal": quantize_money(non_taxable_sum),',
            "    }",
            "",
            "",
        ])

    # Target buggy function (~26 lines) — recorded with exact 1-based line coordinates
    target_start = len(lines) + 1
    lines.extend([
        "def calculate_net_invoice_total(",
        "    order_id: str,",
        "    items: Iterable[LineItem],",
        "    region_code: str,",
        "    tier: ShippingTier = ShippingTier.STANDARD,",
        "    promo: Optional[PromoCode] = None,",
        "    currency: CurrencyCode = CurrencyCode.USD,",
        ") -> InvoiceBreakdown:",
        '    """Compute full invoice breakdown including promo discount, shipping, and tax."""',
        "    valid_items = validate_line_items(items)",
        "    merchandise_subtotal = quantize_money(",
        "        sum((item.subtotal() for item in valid_items), Decimal('0.00'))",
        "    )",
        "    discount_amount, warnings = evaluate_promo_discount(valid_items, promo)",
        "    discounted_subtotal = max(Decimal('0.00'), merchandise_subtotal - discount_amount)",
        "    shipping_quote = estimate_shipping(valid_items, tier, discounted_subtotal)",
        "    tax_rate = lookup_tax_rate(region_code)",
        "    # BUG: applies tax to full merchandise_subtotal instead of discounted_subtotal",
        "    tax_amount = quantize_money(merchandise_subtotal * tax_rate)",
        "    net_total = quantize_money(discounted_subtotal + shipping_quote.total_fee + tax_amount)",
        "    return InvoiceBreakdown(",
        "        order_id=order_id,",
        "        currency=currency,",
        "        merchandise_subtotal=merchandise_subtotal,",
        "        discount_amount=discount_amount,",
        "        shipping_fee=shipping_quote.total_fee,",
        "        tax_amount=tax_amount,",
        "        net_total=net_total,",
        "        warnings=warnings,",
        "    )",
    ])
    target_end = len(lines)
    lines.extend(["", ""])

    # Additional formatting, serialization, and batch reconciliation helpers to reach ~455 lines
    lines.extend([
        "def format_invoice_summary(invoice: InvoiceBreakdown) -> str:",
        '    """Render human-readable multi-line receipt for customer notifications."""',
        "    rows = [",
        '        f"Order: {invoice.order_id} ({invoice.currency.value})",',
        '        f"  Merchandise : {invoice.merchandise_subtotal:.2f}",',
        '        f"  Discount    : -{invoice.discount_amount:.2f}",',
        '        f"  Shipping    : {invoice.shipping_fee:.2f}",',
        '        f"  Tax         : {invoice.tax_amount:.2f}",',
        '        f"  Net Total   : {invoice.net_total:.2f}",',
        "    ]",
        "    if invoice.warnings:",
        '        rows.append("  Warnings:")',
        "        for warn in invoice.warnings:",
        '            rows.append(f"    - {warn}")',
        '    return "\\n".join(rows)',
        "",
        "",
        "def serialize_invoice(invoice: InvoiceBreakdown) -> Dict[str, Any]:",
        '    """Convert InvoiceBreakdown into JSON-safe dictionary payload."""',
        "    return {",
        '        "order_id": invoice.order_id,',
        '        "currency": invoice.currency.value,',
        '        "merchandise_subtotal": str(invoice.merchandise_subtotal),',
        '        "discount_amount": str(invoice.discount_amount),',
        '        "shipping_fee": str(invoice.shipping_fee),',
        '        "tax_amount": str(invoice.tax_amount),',
        '        "net_total": str(invoice.net_total),',
        '        "warnings": list(invoice.warnings),',
        "    }",
        "",
        "",
        "class BatchReconciler:",
        '    """Reconcile daily settlement batches against computed invoices."""',
        "",
        "    def __init__(self, expected_currency: CurrencyCode = CurrencyCode.USD) -> None:",
        "        self.expected_currency = expected_currency",
        "        self._invoices: List[InvoiceBreakdown] = []",
        "",
        "    def add(self, invoice: InvoiceBreakdown) -> None:",
        "        if invoice.currency != self.expected_currency:",
        '            raise ValueError(f"Currency mismatch: {invoice.currency} != {self.expected_currency}")',
        "        self._invoices.append(invoice)",
        "",
        "    def gross_merchandise(self) -> Decimal:",
        "        return quantize_money(sum((i.merchandise_subtotal for i in self._invoices), Decimal('0.00')))",
        "",
        "    def total_discounts(self) -> Decimal:",
        "        return quantize_money(sum((i.discount_amount for i in self._invoices), Decimal('0.00')))",
        "",
        "    def total_tax(self) -> Decimal:",
        "        return quantize_money(sum((i.tax_amount for i in self._invoices), Decimal('0.00')))",
        "",
        "    def total_net(self) -> Decimal:",
        "        return quantize_money(sum((i.net_total for i in self._invoices), Decimal('0.00')))",
        "",
        "    def discrepancy_report(self, settled_amount: Decimal) -> Dict[str, Any]:",
        "        expected = self.total_net()",
        "        delta = quantize_money(settled_amount - expected)",
        "        return {",
        '            "invoice_count": len(self._invoices),',
        '            "expected_net": str(expected),',
        '            "settled_amount": str(quantize_money(settled_amount)),',
        '            "delta": str(delta),',
        '            "balanced": delta == Decimal("0.00"),',
        "        }",
        "",
        "",
        "def build_sample_cart() -> List[LineItem]:",
        '    """Create a deterministic sample cart for smoke verification."""',
        "    return [",
        '        LineItem(sku="KB-001", name="Mechanical Keyboard", unit_price=Decimal("129.00"), quantity=1, weight_grams=950, category="peripherals"),',
        '        LineItem(sku="MS-002", name="Wireless Mouse", unit_price=Decimal("59.50"), quantity=2, weight_grams=180, category="peripherals"),',
        '        LineItem(sku="CB-003", name="Braided USB-C Cable", unit_price=Decimal("14.99"), quantity=2, weight_grams=90, category="accessories"),',
        "    ]",
        "",
        "",
        "def verify_order_invariants(invoice: InvoiceBreakdown) -> List[str]:",
        '    """Check basic accounting invariants on a computed invoice."""',
        "    issues: List[str] = []",
        "    if invoice.discount_amount > invoice.merchandise_subtotal:",
        '        issues.append("Discount exceeds merchandise subtotal")',
        "    if invoice.net_total < Decimal('0.00'):",
        '        issues.append("Net total cannot be negative")',
        "    if invoice.shipping_fee < Decimal('0.00'):",
        '        issues.append("Shipping fee cannot be negative")',
        "    if invoice.tax_amount < Decimal('0.00'):",
        '        issues.append("Tax amount cannot be negative")',
        "    return issues",
        "",
    ])

    # Add typing.Any import cleanly at top (replace typing import line)
    for idx, line in enumerate(lines):
        if line.startswith("from typing import "):
            lines[idx] = "from typing import Any, Dict, Iterable, List, Optional, Tuple"
            break

    source = "\n".join(lines) + "\n"
    return source, target_start, target_end


def _build_noisy_pytest_suite() -> str:
    """
    Generate a realistic pytest test file with 40 passing tests emitting verbose
    setup/teardown logs plus 1 real assertion failure (~260 lines raw output).
    """
    return '''"""Synthetic realistic pytest suite with 40 verbose passing tests + 1 real failure."""

import pytest


@pytest.fixture
def billing_env(request):
    test_name = request.node.name
    print(f"[SETUP] Initializing billing sandbox for {test_name}")
    print(f"[SETUP] Loading regional tax table v2026.1 (9 jurisdictions) & currency rates")
    print(f"[SETUP] Seeding inventory ledger with 12 SKUs and 3 promo policies")
    yield {"region": "US-CA", "tax_rate": 0.0825, "promo_cap": 25.00}
    print(f"[TEARDOWN] Flushing audit log buffer for {test_name}")
    print(f"[TEARDOWN] Releasing mock ledger locks and resetting clock")


@pytest.mark.parametrize("case_id", range(1, 41))
def test_order_pricing_case(billing_env, case_id):
    subtotal = round(25.0 + case_id * 3.75, 2)
    tax = round(subtotal * billing_env["tax_rate"], 2)
    total = round(subtotal + tax, 2)
    print(f"[CASE {case_id:02d}] subtotal={subtotal:.2f} tax={tax:.2f} total={total:.2f}")
    assert total >= subtotal
    assert tax >= 0.0


def test_invoice_tax_applies_after_promo_discount(billing_env):
    """Real regression: tax must be computed on discounted subtotal, not gross subtotal."""
    gross_subtotal = 200.00
    promo_discount = 25.00
    discounted_subtotal = gross_subtotal - promo_discount
    expected_tax = round(discounted_subtotal * billing_env["tax_rate"], 2)  # 14.44
    actual_buggy_tax = round(gross_subtotal * billing_env["tax_rate"], 2)   # 16.50
    print(f"[REGRESSION] expected_tax={expected_tax:.2f} actual_tax={actual_buggy_tax:.2f}")
    assert actual_buggy_tax == expected_tax, (
        f"Tax calculated on pre-discount subtotal: got {actual_buggy_tax:.2f}, expected {expected_tax:.2f}"
    )
'''


def _build_verbose_build_script() -> str:
    """Generate a script emitting 350 lines of realistic passing build/package output."""
    return '''"""Emit 350 lines of realistic passing build and packaging logs."""

import sys

modules = [
    "core/config", "core/schema", "core/errors", "core/metrics", "core/cache",
    "net/client", "net/retry", "net/tls", "net/pool", "net/codec",
    "auth/tokens", "auth/rbac", "auth/oauth", "auth/session", "auth/audit",
    "billing/ledger", "billing/tax", "billing/promo", "billing/invoice", "billing/reconcile",
    "pipeline/ingest", "pipeline/router", "pipeline/enrich", "pipeline/sink", "pipeline/dlq",
]

lines = []
lines.append("=== Build Pipeline v3.4.0 starting (target=release, workers=8) ===")
lines.append("[stage 1/4] Resolving dependency lockfile (118 packages verified, 0 vulnerabilities)")

for idx in range(1, 141):
    mod = modules[(idx - 1) % len(modules)]
    ms = 12 + (idx * 7) % 85
    lines.append(f"[compile {idx:03d}/140] compiled src/{mod}_{idx:03d}.py -> build/obj/{mod}_{idx:03d}.pyc ({ms}ms)")

lines.append("[stage 2/4] Bundling static assets and generating integrity manifests")
for idx in range(1, 121):
    kb = 4.2 + (idx % 19) * 1.3
    lines.append(f"[bundle  {idx:03d}/120] emitted dist/chunks/chunk_{idx:03d}.js ({kb:.1f} kB, sha256=a9f3{idx:04x}c1e2)")

lines.append("[stage 3/4] Running static analysis, type checks, and schema snapshots")
for idx in range(1, 83):
    mod = modules[(idx - 1) % len(modules)]
    lines.append(f"[verify  {idx:03d}/082] OK {mod} (0 errors, 0 warnings, coverage=94.2%)")

lines.append("[stage 4/4] Packaging release wheel and verifying checksums")
lines.append("Artifact: dist/order_engine-3.4.0-py3-none-any.whl (412.6 kB)")
lines.append("Checksums: SHA256SUMS written (14 artifacts verified)")
lines.append("Build succeeded cleanly in 14.28s (0 errors, 0 warnings)")

assert len(lines) == 350, f"Expected 350 lines, got {len(lines)}"
sys.stdout.write("\\n".join(lines) + "\\n")
'''


def _build_500_line_pipeline_module() -> str:
    """
    Generate a realistic 500-line Python module (`event_pipeline.py`) with:
    - lines 1-20: module docstring, imports, and constants
    - lines 220-245: core normalization helper (`normalize_event_envelope`)
    - lines 440-465: main batch handler (`dispatch_event_batch`)
    """
    lines: List[str] = [
        '"""',
        "Streaming Event Ingestion & Routing Pipeline (event_pipeline.py)",
        "Provides envelope normalization, schema routing, deduplication,",
        "dead-letter handling, and batch sink dispatch.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import hashlib",
        "import json",
        "import logging",
        "from dataclasses import dataclass, field",
        "from datetime import datetime, timezone",
        "from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple",
        "",
        'logger = logging.getLogger("event_pipeline")',
        "MAX_BATCH_SIZE = 250",
        "DEFAULT_SCHEMA_VERSION = 3",
        'DEAD_LETTER_TOPIC = "events.dlq.v3"',
        'SUPPORTED_TOPICS = ("orders.created", "orders.paid", "inventory.updated", "alerts.ops")',
        "",
    ]

    # Add dataclass & helper blocks up to line 219
    lines.extend([
        "@dataclass",
        "class RawEvent:",
        "    event_id: str",
        "    topic: str",
        "    payload: Dict[str, Any]",
        "    received_at: str",
        "    source_service: str = 'gateway'",
        "    schema_version: int = DEFAULT_SCHEMA_VERSION",
        "",
        "",
        "@dataclass",
        "class DispatchResult:",
        "    batch_id: str",
        "    accepted: int = 0",
        "    deduplicated: int = 0",
        "    dead_lettered: int = 0",
        "    errors: List[str] = field(default_factory=list)",
        "",
        "",
    ])

    stage_idx = 1
    while len(lines) < 219:
        fn_block = [
            f"def validate_stage_{stage_idx:02d}(payload: Dict[str, Any]) -> Tuple[bool, Optional[str]]:",
            f'    """Validate stage {stage_idx:02d} contract fields and types."""',
            '    if not isinstance(payload, dict):',
            '        return False, "payload must be a dictionary"',
            '    tenant = payload.get("tenant_id")',
            '    if not tenant or not isinstance(tenant, str):',
            '        return False, "missing or invalid tenant_id"',
            '    seq = payload.get("sequence", 0)',
            '    if not isinstance(seq, int) or seq < 0:',
            '        return False, "sequence must be a non-negative integer"',
            "    return True, None",
            "",
            "",
        ]
        if len(lines) + len(fn_block) <= 219:
            lines.extend(fn_block)
            stage_idx += 1
        else:
            while len(lines) < 219:
                lines.append(f"# Pipeline stage registry padding entry {len(lines) + 1}")

    # Lines 220-245: Core middle helper (26 lines)
    assert len(lines) == 219
    lines.extend([
        "def normalize_event_envelope(event: RawEvent) -> Dict[str, Any]:",
        '    """Normalize raw event metadata into canonical routing envelope."""',
        "    canonical_topic = event.topic.strip().lower()",
        "    if canonical_topic not in SUPPORTED_TOPICS:",
        "        canonical_topic = DEAD_LETTER_TOPIC",
        "    canonical_payload = json.dumps(event.payload, sort_keys=True, separators=(',', ':'))",
        "    fingerprint = hashlib.sha256(",
        "        f'{event.event_id}:{canonical_topic}:{canonical_payload}'.encode('utf-8')",
        "    ).hexdigest()[:16]",
        "    normalized_ts = event.received_at.strip() or datetime.now(timezone.utc).isoformat()",
        "    return {",
        '        "event_id": event.event_id.strip(),',
        '        "topic": canonical_topic,',
        '        "source": event.source_service.strip().lower(),',
        '        "schema_version": int(event.schema_version),',
        '        "received_at": normalized_ts,',
        '        "fingerprint": fingerprint,',
        '        "payload": event.payload,',
        '        "is_dead_letter": canonical_topic == DEAD_LETTER_TOPIC,',
        "    }",
        "",
        "",
        "def compute_partition_key(envelope: Dict[str, Any], num_partitions: int = 16) -> int:",
        '    """Deterministically assign a normalized envelope to a sink partition."""',
        '    digest = int(envelope["fingerprint"][:8], 16)',
        "    return digest % max(1, num_partitions)",
    ])
    assert len(lines) == 245

    lines.extend(["", ""])

    # Fill lines 248-439 with realistic routing / sink classes
    router_idx = 1
    while len(lines) < 439:
        block = [
            f"def transform_route_{router_idx:02d}(envelope: Dict[str, Any]) -> Dict[str, Any]:",
            f'    """Apply enrichment rule {router_idx:02d} before downstream sink delivery."""',
            "    enriched = dict(envelope)",
            f'    enriched["route_rule"] = "rule_{router_idx:02d}"',
            '    enriched["partition"] = compute_partition_key(envelope)',
            '    if enriched.get("is_dead_letter"):',
            '        enriched["retryable"] = False',
            "    else:",
            '        enriched["retryable"] = True',
            "    return enriched",
            "",
            "",
        ]
        if len(lines) + len(block) <= 439:
            lines.extend(block)
            router_idx += 1
        else:
            while len(lines) < 439:
                lines.append(f"# Route table metadata line {len(lines) + 1}")

    # Lines 440-465: Bottom handler (26 lines)
    assert len(lines) == 439
    lines.extend([
        "def dispatch_event_batch(",
        "    batch_id: str,",
        "    events: Iterable[RawEvent],",
        "    sink: Callable[[Dict[str, Any]], None],",
        "    seen_fingerprints: Optional[Set[str]] = None,",
        ") -> DispatchResult:",
        '    """Normalize, deduplicate, and dispatch a bounded batch of events."""',
        "    seen = seen_fingerprints if seen_fingerprints is not None else set()",
        "    result = DispatchResult(batch_id=batch_id)",
        "    for idx, raw_event in enumerate(events):",
        "        if idx >= MAX_BATCH_SIZE:",
        '            result.errors.append(f"Batch {batch_id} truncated at {MAX_BATCH_SIZE} events")',
        "            break",
        "        envelope = normalize_event_envelope(raw_event)",
        '        fp = envelope["fingerprint"]',
        "        if fp in seen:",
        "            result.deduplicated += 1",
        "            continue",
        "        seen.add(fp)",
        '        if envelope["is_dead_letter"]:',
        "            result.dead_lettered += 1",
        "        else:",
        "            result.accepted += 1",
        "        sink(envelope)",
        "    return result",
        "",
    ])
    assert len(lines) == 465

    # Pad cleanly to exactly 500 lines with realistic footer helpers
    footer = [
        "def summarize_dispatch(result: DispatchResult) -> str:",
        '    """Format concise operational summary for batch metrics logging."""',
        "    return (",
        '        f"batch={result.batch_id} accepted={result.accepted} "',
        '        f"dedup={result.deduplicated} dlq={result.dead_lettered} "',
        '        f"errors={len(result.errors)}"',
        "    )",
        "",
        "",
        "class InMemorySink:",
        '    """Deterministic sink collector for integration tests and replays."""',
        "",
        "    def __init__(self) -> None:",
        "        self.records: List[Dict[str, Any]] = []",
        "",
        "    def __call__(self, envelope: Dict[str, Any]) -> None:",
        "        self.records.append(envelope)",
        "",
        "    def count_by_topic(self) -> Dict[str, int]:",
        "        counts: Dict[str, int] = {}",
        "        for rec in self.records:",
        '            topic = str(rec.get("topic", "unknown"))',
        "            counts[topic] = counts.get(topic, 0) + 1",
        "        return counts",
        "",
        "    def clear(self) -> None:",
        "        self.records.clear()",
        "",
        "def create_health_payload() -> Dict[str, Any]:",
        '    """Return static pipeline capability metadata."""',
        "    return {",
        '        "max_batch_size": MAX_BATCH_SIZE,',
        '        "schema_version": DEFAULT_SCHEMA_VERSION,',
        '        "topics": list(SUPPORTED_TOPICS),',
    ]
    lines.extend(footer)
    # Close create_health_payload exactly at line 500
    assert len(lines) == 499
    lines.append("    }")
    assert len(lines) == 500
    return "\n".join(lines) + "\n"


def _build_broken_command_script() -> str:
    """
    Generate a failing script (~180 lines of noisy diagnostic output + fatal
    ValueError) that also increments a counter file every time the child
    process actually runs.
    """
    return '''"""Deterministic failing migration checker that records every child execution."""

import sys
from pathlib import Path

counter_file = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if counter_file is not None:
    with counter_file.open("a", encoding="utf-8") as fh:
        fh.write("exec\\n")

lines = []
lines.append("=== Database Migration Verifier v2.4 ===")
lines.append("Connecting to local sqlite shadow catalog (read-only dry run)")
for idx in range(1, 165):
    lines.append(
        f"[check {idx:03d}/164] verified table_idx_{idx:03d} constraints=OK foreign_keys=OK checksum=7c1e{idx:04x}"
    )

lines.append("Applying pending migration migrations/042_billing_ledger_v3.sql ...")
lines.append("Traceback (most recent call last):")
lines.append('  File "scripts/verify_migrations.py", line 184, in <module>')
lines.append("    main()")
lines.append('  File "scripts/verify_migrations.py", line 142, in main')
lines.append('    validate_schema_header("migrations/042_billing_ledger_v3.sql")')
lines.append('  File "scripts/verify_migrations.py", line 97, in validate_schema_header')
lines.append('    raise ValueError("Invalid schema version 2.9 in migrations/042_billing_ledger_v3.sql (expected 3.0)")')
lines.append("ValueError: Invalid schema version '2.9' in migrations/042_billing_ledger_v3.sql (expected 3.0)")

sys.stdout.write("\\n".join(lines[:167]) + "\\n")
sys.stderr.write("\\n".join(lines[167:]) + "\\n")
sys.exit(1)
'''


# ---------------------------------------------------------------------------
# Benchmark Data Structures
# ---------------------------------------------------------------------------

@dataclass
class ScenarioResult:
    id: int
    name: str
    description: str
    baseline_chars: int
    baseline_tokens: int
    tb_tool_calls: int
    tb_chars: int
    tb_tokens: int
    gross_tokens_saved: int
    gross_pct_saved: float
    notes: str


# ---------------------------------------------------------------------------
# Core Measurement Helpers
# ---------------------------------------------------------------------------

def _serialize_mcp_tool(tool_obj: Any) -> Dict[str, Any]:
    """Serialize an MCP Tool object into a clean JSON-compatible dict."""
    if hasattr(tool_obj, "model_dump"):
        return tool_obj.model_dump(exclude_none=True)
    if hasattr(tool_obj, "dict"):
        return tool_obj.dict(exclude_none=True)
    if isinstance(tool_obj, dict):
        return tool_obj
    return {
        "name": getattr(tool_obj, "name", ""),
        "description": getattr(tool_obj, "description", ""),
        "inputSchema": getattr(tool_obj, "inputSchema", {}),
    }


def _measure_fixed_overhead(mcp_server: Any) -> Dict[str, Any]:
    """
    Explicitly measure fixed per-session TokenBouncer overhead:
      1. Actual token count of `tokenbouncer/RULES_TEMPLATE.md`
      2. Actual token count of the 3 core MCP tool schemas from `mcp.list_tools()`
    """
    rules_text = RULES_TEMPLATE_PATH.read_text(encoding="utf-8")
    rules_tokens = count_tokens(rules_text)

    all_tools = asyncio.run(mcp_server.list_tools())
    by_name = {getattr(t, "name", ""): _serialize_mcp_tool(t) for t in all_tools}
    missing = [name for name in CORE_TOOL_NAMES if name not in by_name]
    if missing:
        raise RuntimeError(f"Missing core MCP tools from mcp.list_tools(): {missing}")

    core_schemas = [by_name[name] for name in CORE_TOOL_NAMES]
    schema_json = json.dumps(core_schemas, separators=(",", ":"), sort_keys=True)
    schema_tokens = count_tokens(schema_json)

    per_tool_tokens = {
        name: count_tokens(json.dumps(by_name[name], separators=(",", ":"), sort_keys=True))
        for name in CORE_TOOL_NAMES
    }

    return {
        "rules_path": "tokenbouncer/RULES_TEMPLATE.md",
        "rules_chars": len(rules_text),
        "rules_tokens": rules_tokens,
        "schema_tools": list(CORE_TOOL_NAMES),
        "schema_chars": len(schema_json),
        "schema_tokens": schema_tokens,
        "per_tool_schema_tokens": per_tool_tokens,
        "fixed_overhead_tokens": rules_tokens + schema_tokens,
    }


def _run_raw_subprocess(argv: List[str], cwd: Path) -> Tuple[str, int]:
    """Baseline unpruned subprocess execution returning combined stdout + stderr."""
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    combined = (proc.stdout or "") + (("\n--- STDERR ---\n" + proc.stderr) if proc.stderr else "")
    return combined.strip(), proc.returncode


# ---------------------------------------------------------------------------
# Benchmark Execution
# ---------------------------------------------------------------------------

def run_benchmark() -> Dict[str, Any]:
    """Execute all 5 A/B scenarios in an isolated temporary workspace."""
    saved_env = {
        k: os.environ.get(k)
        for k in (
            "TOKENBOUNCER_DIR",
            "TOKENBOUNCER_ROOT",
            "TOKENBOUNCER_DISABLE",
            "TOKENBOUNCER_BYPASS",
            "TOKENBOUNCER_ENABLE_VAULT",
        )
    }

    with tempfile.TemporaryDirectory(
        prefix="tokenbouncer_ab_eval_",
        ignore_cleanup_errors=True,
    ) as tmp_str:
        ws = Path(tmp_str).resolve()
        tb_dir = ws / ".tokenbouncer"
        tb_dir.mkdir(parents=True, exist_ok=True)

        os.environ["TOKENBOUNCER_DIR"] = str(tb_dir)
        os.environ["TOKENBOUNCER_ROOT"] = str(ws)
        os.environ.pop("TOKENBOUNCER_DISABLE", None)
        os.environ.pop("TOKENBOUNCER_BYPASS", None)
        os.environ["TOKENBOUNCER_ENABLE_VAULT"] = "0"

        try:
            # Import TokenBouncer AFTER setting isolated env vars
            from tokenbouncer.cli_interceptor import peek_target, run_command_pruned
            from tokenbouncer.local_scout import scout_file
            from tokenbouncer.server import mcp
            from tokenbouncer.state_db import GLOBAL_STATE_DB

            # Ensure clean state inside the temp workspace DB
            GLOBAL_STATE_DB.reset_all()

            # 0. Fixed Overhead (never hidden)
            overhead = _measure_fixed_overhead(mcp)

            scenarios: List[ScenarioResult] = []

            # ---------------------------------------------------------------
            # Scenario 1: Scout & fix a bug in a large Python module (~450 lines)
            # ---------------------------------------------------------------
            order_src, bug_start, bug_end = _build_large_order_module()
            order_file = ws / "order_processor.py"
            order_file.write_text(order_src, encoding="utf-8")
            order_line_count = len(order_src.splitlines())

            s1_base_text = order_src
            s1_scout = scout_file("order_processor.py", scale="structural", cwd=str(ws))
            s1_peek = peek_target("order_processor.py", lines=[bug_start, bug_end], cwd=str(ws))
            assert "calculate_net_invoice_total" in s1_scout, "Scout output missing target function"
            assert "BUG: applies tax to full merchandise_subtotal" in s1_peek, "Peek output missing target bug"

            s1_tb_text = s1_scout + "\n" + s1_peek
            s1_base_tok = count_tokens(s1_base_text)
            s1_tb_tok = count_tokens(s1_scout) + count_tokens(s1_peek)
            s1_saved = s1_base_tok - s1_tb_tok
            scenarios.append(
                ScenarioResult(
                    id=1,
                    name="Scout & inspect bug in large Python module",
                    description=(
                        f"Locate and inspect buggy `calculate_net_invoice_total` (lines {bug_start}-{bug_end}) "
                        f"in a {order_line_count}-line module: raw read vs `bouncer_scout(structural)` + `bouncer_peek`."
                    ),
                    baseline_chars=len(s1_base_text),
                    baseline_tokens=s1_base_tok,
                    tb_tool_calls=2,
                    tb_chars=len(s1_tb_text),
                    tb_tokens=s1_tb_tok,
                    gross_tokens_saved=s1_saved,
                    gross_pct_saved=round((s1_saved / s1_base_tok) * 100.0, 1) if s1_base_tok else 0.0,
                    notes=f"{order_line_count} lines -> L1 AST skeleton + {bug_end - bug_start + 1}-line slice",
                )
            )

            # ---------------------------------------------------------------
            # Scenario 2: Noisy failing pytest run (40 passing + 1 real failure)
            # ---------------------------------------------------------------
            pytest_file = ws / "test_order_suite.py"
            pytest_file.write_text(_build_noisy_pytest_suite(), encoding="utf-8")
            pytest_argv = [sys.executable, "-m", "pytest", "-vv", "-s", "test_order_suite.py"]

            s2_base_text, s2_base_rc = _run_raw_subprocess(pytest_argv, cwd=ws)
            s2_tb_text, s2_tb_rc = run_command_pruned(pytest_argv, cwd=str(ws), session_id="bench_s2")
            assert s2_base_rc != 0 and s2_tb_rc != 0, "Expected failing pytest exit code"
            assert "Tax calculated on pre-discount subtotal" in s2_tb_text, "Pruned pytest output lost failure reason"
            assert "[Cached: #" in s2_tb_text, "Pruned pytest output missing cache pointer"

            s2_base_lines = len(s2_base_text.splitlines())
            s2_tb_lines = len(s2_tb_text.splitlines())
            s2_base_tok = count_tokens(s2_base_text)
            s2_tb_tok = count_tokens(s2_tb_text)
            s2_saved = s2_base_tok - s2_tb_tok
            scenarios.append(
                ScenarioResult(
                    id=2,
                    name="Noisy failing pytest run (40 pass + 1 fail)",
                    description=(
                        f"Verbose `pytest -vv -s` with 40 passing tests + setup/teardown logs and 1 real "
                        f"assertion failure ({s2_base_lines} raw lines -> {s2_tb_lines} pruned lines)."
                    ),
                    baseline_chars=len(s2_base_text),
                    baseline_tokens=s2_base_tok,
                    tb_tool_calls=1,
                    tb_chars=len(s2_tb_text),
                    tb_tokens=s2_tb_tok,
                    gross_tokens_saved=s2_saved,
                    gross_pct_saved=round((s2_saved / s2_base_tok) * 100.0, 1) if s2_base_tok else 0.0,
                    notes=f"{s2_base_lines} raw lines -> {s2_tb_lines} lines (failure preserved + #hash cache)",
                )
            )

            # ---------------------------------------------------------------
            # Scenario 3: Verbose passing build log (350 lines -> head+tail)
            # ---------------------------------------------------------------
            build_script = ws / "emit_build_log.py"
            build_script.write_text(_build_verbose_build_script(), encoding="utf-8")
            build_argv = [sys.executable, "emit_build_log.py"]

            s3_base_text, s3_base_rc = _run_raw_subprocess(build_argv, cwd=ws)
            s3_tb_text, s3_tb_rc = run_command_pruned(build_argv, cwd=str(ws), session_id="bench_s3")
            assert s3_base_rc == 0 and s3_tb_rc == 0, "Expected passing build exit code"
            assert "lines omitted" in s3_tb_text, "Expected head+tail truncation (>150 lines)"
            assert "[Cached: #" in s3_tb_text, "Pruned build output missing cache pointer"

            s3_base_lines = len(s3_base_text.splitlines())
            s3_tb_lines = len(s3_tb_text.splitlines())
            s3_base_tok = count_tokens(s3_base_text)
            s3_tb_tok = count_tokens(s3_tb_text)
            s3_saved = s3_base_tok - s3_tb_tok
            scenarios.append(
                ScenarioResult(
                    id=3,
                    name="Verbose passing build log (350 lines)",
                    description=(
                        f"Passing build emitting {s3_base_lines} lines of compile/bundle/verify logs: "
                        f"raw stdout vs head(50)+tail(50) truncation + `#hash` pointer."
                    ),
                    baseline_chars=len(s3_base_text),
                    baseline_tokens=s3_base_tok,
                    tb_tool_calls=1,
                    tb_chars=len(s3_tb_text),
                    tb_tokens=s3_tb_tok,
                    gross_tokens_saved=s3_saved,
                    gross_pct_saved=round((s3_saved / s3_base_tok) * 100.0, 1) if s3_base_tok else 0.0,
                    notes=f"{s3_base_lines} lines -> {s3_tb_lines} lines (50 head + 50 tail + #hash)",
                )
            )

            # ---------------------------------------------------------------
            # Scenario 4: Multi-slice inspection across a 500-line module
            # ---------------------------------------------------------------
            pipe_src = _build_500_line_pipeline_module()
            pipe_file = ws / "event_pipeline.py"
            pipe_file.write_text(pipe_src, encoding="utf-8")
            pipe_line_count = len(pipe_src.splitlines())

            s4_base_text = pipe_src
            s4_tb_text = peek_target(
                "event_pipeline.py",
                lines=[[1, 20], [220, 245], [440, 465]],
                cwd=str(ws),
            )
            assert "SUPPORTED_TOPICS" in s4_tb_text, "Multi-slice missing top imports/constants"
            assert "def normalize_event_envelope" in s4_tb_text, "Multi-slice missing middle helper"
            assert "def dispatch_event_batch" in s4_tb_text, "Multi-slice missing bottom handler"

            s4_base_tok = count_tokens(s4_base_text)
            s4_tb_tok = count_tokens(s4_tb_text)
            s4_saved = s4_base_tok - s4_tb_tok
            scenarios.append(
                ScenarioResult(
                    id=4,
                    name="Multi-slice inspection on 500-line module",
                    description=(
                        f"Inspect imports (1-20), middle helper (220-245), and bottom handler (440-465) "
                        f"in a {pipe_line_count}-line file via a single multi-slice `bouncer_peek`."
                    ),
                    baseline_chars=len(s4_base_text),
                    baseline_tokens=s4_base_tok,
                    tb_tool_calls=1,
                    tb_chars=len(s4_tb_text),
                    tb_tokens=s4_tb_tok,
                    gross_tokens_saved=s4_saved,
                    gross_pct_saved=round((s4_saved / s4_base_tok) * 100.0, 1) if s4_base_tok else 0.0,
                    notes=f"{pipe_line_count} lines -> 3 slices (72 lines total) in 1 call",
                )
            )

            # ---------------------------------------------------------------
            # Scenario 5: 3-strike identical failing command loop
            # ---------------------------------------------------------------
            broken_script = ws / "run_broken_check.py"
            broken_script.write_text(_build_broken_command_script(), encoding="utf-8")

            base_counter = ws / "baseline_runs.txt"
            tb_counter = ws / "tb_runs.txt"

            base_argv_s5 = [sys.executable, "run_broken_check.py", str(base_counter)]
            tb_argv_s5 = [sys.executable, "run_broken_check.py", str(tb_counter)]

            s5_base_outputs: List[str] = []
            for _ in range(3):
                out_raw, rc_raw = _run_raw_subprocess(base_argv_s5, cwd=ws)
                assert rc_raw != 0
                s5_base_outputs.append(out_raw)

            s5_tb_outputs: List[str] = []
            for attempt in range(1, 4):
                out_tb, rc_tb = run_command_pruned(tb_argv_s5, cwd=str(ws), session_id="bench_s5")
                assert rc_tb != 0
                s5_tb_outputs.append(out_tb)

            base_exec_count = len(base_counter.read_text(encoding="utf-8").splitlines())
            tb_exec_count = len(tb_counter.read_text(encoding="utf-8").splitlines())
            assert base_exec_count == 3, f"Expected 3 baseline runs, got {base_exec_count}"
            assert tb_exec_count == 2, f"Expected 2 TB runs (Strike 3 blocked pre-exec), got {tb_exec_count}"
            assert "CIRCUIT BREAKER TRIPPED" in s5_tb_outputs[2], "Strike 3 was not blocked by circuit breaker"

            s5_base_tok = sum(count_tokens(o) for o in s5_base_outputs)
            s5_tb_tok = sum(count_tokens(o) for o in s5_tb_outputs)
            s5_saved = s5_base_tok - s5_tb_tok
            scenarios.append(
                ScenarioResult(
                    id=5,
                    name="3-strike identical failing command loop",
                    description=(
                        "Agent retries the same failing ~180-line command 3 times: "
                        "Baseline runs child process 3x (~540 lines) vs TokenBouncer v3 pruning "
                        "Strikes 1-2 and blocking Strike 3 pre-execution (child runs 2x)."
                    ),
                    baseline_chars=sum(len(o) for o in s5_base_outputs),
                    baseline_tokens=s5_base_tok,
                    tb_tool_calls=3,
                    tb_chars=sum(len(o) for o in s5_tb_outputs),
                    tb_tokens=s5_tb_tok,
                    gross_tokens_saved=s5_saved,
                    gross_pct_saved=round((s5_saved / s5_base_tok) * 100.0, 1) if s5_base_tok else 0.0,
                    notes=f"Child executions: Baseline={base_exec_count}, TB={tb_exec_count} (Strike 3 blocked pre-exec)",
                )
            )

            # ---------------------------------------------------------------
            # Aggregate Session Accounting (Gross vs Net after Fixed Overhead)
            # ---------------------------------------------------------------
            total_baseline_tokens = sum(s.baseline_tokens for s in scenarios)
            total_tb_gross_tokens = sum(s.tb_tokens for s in scenarios)
            total_tb_calls = sum(s.tb_tool_calls for s in scenarios)

            fixed_overhead_tokens = overhead["fixed_overhead_tokens"]
            total_tb_net_tokens = total_tb_gross_tokens + fixed_overhead_tokens

            gross_saved_tokens = total_baseline_tokens - total_tb_gross_tokens
            gross_saved_pct = (
                round((gross_saved_tokens / total_baseline_tokens) * 100.0, 1)
                if total_baseline_tokens
                else 0.0
            )

            net_saved_tokens = total_baseline_tokens - total_tb_net_tokens
            net_saved_pct = (
                round((net_saved_tokens / total_baseline_tokens) * 100.0, 1)
                if total_baseline_tokens
                else 0.0
            )

            avg_saved_per_call = gross_saved_tokens / total_tb_calls if total_tb_calls else 0.0
            avg_saved_per_scenario = gross_saved_tokens / len(scenarios) if scenarios else 0.0
            breakeven_calls_exact = (
                round(fixed_overhead_tokens / avg_saved_per_call, 2) if avg_saved_per_call > 0 else None
            )
            breakeven_calls_ceil = (
                math.ceil(fixed_overhead_tokens / avg_saved_per_call) if avg_saved_per_call > 0 else None
            )
            breakeven_scenarios_exact = (
                round(fixed_overhead_tokens / avg_saved_per_scenario, 2) if avg_saved_per_scenario > 0 else None
            )

            return {
                "metadata": {
                    "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "python_version": platform.python_version(),
                    "platform": f"{platform.system()} {platform.release()}",
                    "tokenizer_method": TOKENIZER_METHOD,
                    "isolated_workspace": True,
                },
                "fixed_overhead": overhead,
                "scenarios": [asdict(s) for s in scenarios],
                "aggregate": {
                    "scenario_count": len(scenarios),
                    "total_tb_tool_calls": total_tb_calls,
                    "total_baseline_tokens": total_baseline_tokens,
                    "total_tb_gross_tokens": total_tb_gross_tokens,
                    "fixed_overhead_tokens": fixed_overhead_tokens,
                    "total_tb_net_tokens": total_tb_net_tokens,
                    "gross_saved_tokens": gross_saved_tokens,
                    "gross_saved_pct": gross_saved_pct,
                    "net_saved_tokens": net_saved_tokens,
                    "net_saved_pct": net_saved_pct,
                    "avg_gross_saved_per_tb_call": round(avg_saved_per_call, 1),
                    "avg_gross_saved_per_scenario": round(avg_saved_per_scenario, 1),
                    "breakeven_tb_calls_exact": breakeven_calls_exact,
                    "breakeven_tb_calls_ceil": breakeven_calls_ceil,
                    "breakeven_scenarios_exact": breakeven_scenarios_exact,
                },
            }
        finally:
            gc.collect()
            for key, val in saved_env.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val


# ---------------------------------------------------------------------------
# Markdown + Console Formatting
# ---------------------------------------------------------------------------

def render_markdown(report: Dict[str, Any]) -> str:
    meta = report["metadata"]
    ov = report["fixed_overhead"]
    agg = report["aggregate"]
    scenarios = report["scenarios"]

    per_tool_parts = ", ".join(
        f"`{name}`: {tok:,}" for name, tok in ov["per_tool_schema_tokens"].items()
    )

    lines = [
        "# TokenBouncer v3 — Deterministic Trimmer Micro-Benchmark (Synthetic Worst-Case Logs)",
        "",
        "Generated automatically by [`benchmarks/run_ab_eval.py`](run_ab_eval.py) against live TokenBouncer v3",
        "functions (`scout_file`, `peek_target`, `run_command_pruned`) in an isolated temporary workspace.",
        "",
        "> **Scope & Caveat:** This micro-benchmark executes **0 LLM calls** and compares TokenBouncer's deterministic trimmers against raw full-file/full-log synthetic worst-case payloads. It **does not prove end-to-end token savings against native `Grep`/`tail` workflows** or real multi-turn agent sessions.",
        "",
        "## Methodology & Environment",
        "",
        f"- **Generated (UTC):** `{meta['generated_at_utc']}`",
        f"- **Runtime:** Python `{meta['python_version']}` on `{meta['platform']}`",
        f"- **Token Counting Method:** `{meta['tokenizer_method']}`",
        "- **LLM Calls Executed:** `0` (deterministic local trimmer micro-benchmark only).",
        "- **Isolation:** Executed inside `tempfile.TemporaryDirectory()` with `TOKENBOUNCER_DIR` and `TOKENBOUNCER_ROOT` pointed inside the temp directory (zero repo or `~/.tokenbouncer/` side effects).",
        "- **Honest Accounting:** Fixed per-session prompt overhead (`RULES_TEMPLATE.md` + compact JSON schemas for the 3 core MCP tools from `mcp.list_tools()`) is measured directly and deducted from gross tool-output savings to compute **Net Savings**.",
        "",
        "## Fixed Session Overhead (Measured Directly)",
        "",
        "| Component | Source | Chars | Tokens |",
        "| --- | --- | ---: | ---: |",
        f"| Rules Prompt | `{ov['rules_path']}` | {ov['rules_chars']:,} | {ov['rules_tokens']:,} |",
        f"| MCP Tool Schemas (3 core tools) | `mcp.list_tools()` ({per_tool_parts}) | {ov['schema_chars']:,} | {ov['schema_tokens']:,} |",
        f"| **Total Fixed Overhead** | **Paid once per session** | **{ov['rules_chars'] + ov['schema_chars']:,}** | **{ov['fixed_overhead_tokens']:,}** |",
        "",
        "## Per-Scenario Results (Gross Tool Output)",
        "",
        "| # | Scenario | TB Calls | Baseline Tokens | TokenBouncer v3 Tokens | Gross Saved | Gross % | Notes |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    for s in scenarios:
        lines.append(
            f"| {s['id']} | {s['name']} | {s['tb_tool_calls']} | "
            f"{s['baseline_tokens']:,} | {s['tb_tokens']:,} | "
            f"{s['gross_tokens_saved']:,} | {s['gross_pct_saved']:.1f}% | {s['notes']} |"
        )

    lines.extend([
        "",
        "## Aggregate 5-Scenario Session Summary (Gross vs. Net)",
        "",
        "| Metric | Tokens | % of Baseline |",
        "| --- | ---: | ---: |",
        f"| Total Baseline Tokens (raw reads + raw command output) | {agg['total_baseline_tokens']:,} | 100.0% |",
        f"| Total TokenBouncer v3 Tool Output Tokens (Gross) | {agg['total_tb_gross_tokens']:,} | {round((agg['total_tb_gross_tokens'] / agg['total_baseline_tokens']) * 100.0, 1):.1f}% |",
        f"| Fixed Session Overhead (`RULES_TEMPLATE.md` + 3 MCP Schemas) | +{agg['fixed_overhead_tokens']:,} | +{round((agg['fixed_overhead_tokens'] / agg['total_baseline_tokens']) * 100.0, 1):.1f}% |",
        f"| **Total TokenBouncer v3 Tokens incl. Fixed Overhead (Net)** | **{agg['total_tb_net_tokens']:,}** | **{round((agg['total_tb_net_tokens'] / agg['total_baseline_tokens']) * 100.0, 1):.1f}%** |",
        f"| **Gross Savings (excluding fixed overhead)** | **{agg['gross_saved_tokens']:,}** | **{agg['gross_saved_pct']:.1f}%** |",
        f"| **Net Savings (after deducting fixed overhead)** | **{agg['net_saved_tokens']:,}** | **{agg['net_saved_pct']:.1f}%** |",
        "",
        "### Amortization & Breakeven",
        "",
        f"- **Average Gross Savings per TokenBouncer Tool Call:** `{agg['avg_gross_saved_per_tb_call']:,}` tokens/call across `{agg['total_tb_tool_calls']}` calls.",
        f"- **Average Gross Savings per Scenario:** `{agg['avg_gross_saved_per_scenario']:,}` tokens/scenario across `{agg['scenario_count']}` scenarios.",
        f"- **Breakeven Point:** `{agg['breakeven_tb_calls_ceil']}` typical TokenBouncer tool calls (`{agg['breakeven_tb_calls_exact']}` exact calls, or `{agg['breakeven_scenarios_exact']}` scenarios) fully amortize the `{agg['fixed_overhead_tokens']:,}`-token fixed session overhead.",
        "",
        "## Embedded JSON Summary",
        "",
        "```json",
        json.dumps(report, indent=2),
        "```",
        "",
    ])
    return "\n".join(lines)


def print_console_summary(report: Dict[str, Any]) -> None:
    ov = report["fixed_overhead"]
    agg = report["aggregate"]
    print(f"TokenBouncer v3 Deterministic Trimmer Micro-Benchmark ({report['metadata']['tokenizer_method']})")
    print("Note: 0 LLM calls; synthetic worst-case payloads (does not prove end-to-end savings vs Grep/tail).")
    print("-" * 92)
    print(
        f"Fixed Session Overhead: {ov['fixed_overhead_tokens']:,} tokens "
        f"(RULES_TEMPLATE.md: {ov['rules_tokens']:,} + 3 MCP schemas: {ov['schema_tokens']:,})"
    )
    print("-" * 92)
    print(f"{'#':>2}  {'Scenario':<44} {'Base':>8} {'TB v3':>8} {'Saved':>8} {'%':>6}")
    print("-" * 92)
    for s in report["scenarios"]:
        print(
            f"{s['id']:>2}  {s['name'][:44]:<44} "
            f"{s['baseline_tokens']:>8,} {s['tb_tokens']:>8,} "
            f"{s['gross_tokens_saved']:>8,} {s['gross_pct_saved']:>5.1f}%"
        )
    print("-" * 92)
    print(f"Total Baseline Tokens:               {agg['total_baseline_tokens']:>8,}")
    print(f"Total TokenBouncer v3 (Gross):       {agg['total_tb_gross_tokens']:>8,}")
    print(f"Fixed Session Overhead:             +{agg['fixed_overhead_tokens']:>8,}")
    print(f"Total TokenBouncer v3 (Net):         {agg['total_tb_net_tokens']:>8,}")
    print(f"Gross Savings:                       {agg['gross_saved_tokens']:>8,} ({agg['gross_saved_pct']:.1f}%)")
    print(f"Net Savings (after Fixed Overhead):  {agg['net_saved_tokens']:>8,} ({agg['net_saved_pct']:.1f}%)")
    print(
        f"Breakeven:                           {agg['breakeven_tb_calls_ceil']} TB calls "
        f"({agg['breakeven_tb_calls_exact']} exact calls; avg {agg['avg_gross_saved_per_tb_call']:,} tok/call)"
    )


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run TokenBouncer v3 deterministic trimmer micro-benchmark (0 LLM calls, synthetic worst-case logs)."
    )
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout instead of table.")
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not overwrite benchmarks/results_v3.md.",
    )
    args = parser.parse_args(argv)

    report = run_benchmark()

    if not args.no_write:
        RESULTS_MD_PATH.parent.mkdir(parents=True, exist_ok=True)
        RESULTS_MD_PATH.write_text(render_markdown(report), encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_console_summary(report)
        if not args.no_write:
            print(f"\nWrote Markdown report: {RESULTS_MD_PATH}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
