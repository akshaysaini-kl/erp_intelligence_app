"""Create the Business Rules and Rule Sets for every remaining ERP process.

Covers Purchase Receipt and Stock Entry, Purchase Invoice, the approve / update / cancel
steps of Purchase Orders, Sales Orders and Pick Lists, and the master data DocTypes. It
also appends the missing PRE_COMMIT rule to "Delivery Note - Submit" and
"Sales Invoice - Submit" and the brand drop-ship field guard to "Purchase Order - Create".

Safe to run again: existing rules and rule sets, including desk edits, are left
untouched; an addition is appended only when the set does not have that rule yet. Run by
hand with ``bench --site <site> execute erp_intelligence.patches.seed_all_process_rule_sets.execute``.
"""

from erp_intelligence.services.business_rules.pilots.masters import seed_masters_rule_sets
from erp_intelligence.services.business_rules.pilots.order_lifecycle import seed_order_lifecycle_rule_sets
from erp_intelligence.services.business_rules.pilots.purchase_invoice import seed_purchase_invoice_rule_sets
from erp_intelligence.services.business_rules.pilots.stock_flow import seed_stock_flow_rule_sets


def execute():
    seed_stock_flow_rule_sets()
    seed_purchase_invoice_rule_sets()
    seed_order_lifecycle_rule_sets()
    seed_masters_rule_sets()
