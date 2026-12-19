"""Customer selection for the Recruitment command-line tools."""
from contextlib import contextmanager

from app.core import tenancy


def add_customer_argument(parser):
    parser.add_argument("--customer", help="Customer code. Required when TENANCY_MODE=multi.")


@contextmanager
def customer_context(parser, args):
    if tenancy.is_multi_tenant() and not args.customer:
        parser.error("--customer is required when TENANCY_MODE=multi.")
    try:
        tenant = tenancy.get_tenant(args.customer or tenancy.DEFAULT_SLUG)
    except tenancy.UnknownTenantError as exc:
        parser.error(str(exc))
    with tenancy.use_tenant(tenant):
        yield tenant
