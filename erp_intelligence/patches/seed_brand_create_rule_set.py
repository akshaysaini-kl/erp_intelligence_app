"""Create the Business Rules and the "Brand - Create" Rule Set if they are missing.

Safe to run again: existing rules and the rule set, including any edited in the desk,
are left untouched. On a site where the app was installed after this patch was
written, run it by hand:
``bench --site <site> execute erp_intelligence.patches.seed_brand_create_rule_set.execute``
and commit with ``bench --site <site> execute frappe.db.commit``.
"""

from erp_intelligence.services.business_rules.pilots.brand_create import (
    seed_brand_create_rule_set,
)


def execute():
    seed_brand_create_rule_set()
