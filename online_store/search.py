from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
import re
from typing import Callable, Iterable, TypeVar

from django.db.models import Case, DecimalField, ExpressionWrapper, F, Q, Value, When

T = TypeVar('T')


def parse_decimal_param(raw: str | None) -> Decimal | None:
    cleaned = (raw or '').strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def parse_int_param(raw: str | None) -> int | None:
    cleaned = (raw or '').strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _normalize_text(text: str | None) -> str:
    return re.sub(r'\s+', ' ', (text or '').strip().lower())


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle:
        return True
    it = iter(haystack)
    return all(ch in it for ch in needle)


def fuzzy_score_fields(query: str, fields: Iterable[str]) -> float:
    """
    Score how closely `query` matches any string in `fields` on a 0..100 scale.
    Combines exact, prefix, substring, multi-token, ordered subsequence, and
    SequenceMatcher typo-tolerant similarity.
    """
    q_norm = _normalize_text(query)
    if not q_norm:
        return 100.0

    q_compact = q_norm.replace(' ', '')
    q_tokens = [tok for tok in re.split(r'[\s\-_,/]+', q_norm) if tok]
    cleaned_fields = [_normalize_text(f) for f in fields if f and str(f).strip()]
    if not cleaned_fields:
        return 0.0

    best = 0.0
    combined = ' '.join(cleaned_fields)
    combined_words = [w for w in re.split(r'[\s\-_,/]+', combined) if w]

    for idx, text in enumerate(cleaned_fields):
        # Slight boost for primary fields (product name / store name / order id)
        weight_bonus = 4.0 if idx == 0 else 0.0
        if text == q_norm:
            best = max(best, 100.0)
            continue
        if text.startswith(q_norm):
            best = max(best, 92.0 + weight_bonus)
            continue
        if q_norm in text:
            best = max(best, 84.0 + weight_bonus)
            continue

        words = [w for w in re.split(r'[\s\-_,/]+', text) if w]
        for word in words:
            if word.startswith(q_norm):
                best = max(best, 82.0 + weight_bonus)
            elif q_norm in word:
                best = max(best, 76.0 + weight_bonus)
            elif len(q_norm) >= 3:
                sim = SequenceMatcher(None, q_norm, word).ratio()
                if sim >= 0.62:
                    best = max(best, 40.0 + sim * 38.0 + weight_bonus)

        if len(q_norm) >= 3:
            whole_sim = SequenceMatcher(None, q_norm, text).ratio()
            if whole_sim >= 0.56:
                best = max(best, 38.0 + whole_sim * 40.0 + weight_bonus)

            compact_text = text.replace(' ', '')
            if len(q_compact) >= 3 and _is_subsequence(q_compact, compact_text):
                # Prefer tighter subsequences over long sparse matches
                density = len(q_compact) / max(len(compact_text), 1)
                best = max(best, 54.0 + min(density * 25.0, 20.0))

    # Multi-token query matching across all fields (e.g. "sugar sweetco" or "suger 50kg")
    if len(q_tokens) > 1:
        token_scores = []
        for tok in q_tokens:
            if tok in combined:
                token_scores.append(82.0)
            else:
                word_best = max(
                    (SequenceMatcher(None, tok, w).ratio() for w in combined_words),
                    default=0.0,
                )
                if word_best >= 0.65:
                    token_scores.append(40.0 + word_best * 38.0)
        if len(token_scores) == len(q_tokens):
            best = max(best, sum(token_scores) / len(token_scores))

    return round(best, 2)


def fuzzy_filter_and_rank(
    items: Iterable[T],
    query: str,
    fields_fn: Callable[[T], Iterable[str]],
    *,
    min_score: float = 52.0,
    preserve_order: bool = False,
) -> list[T]:
    """
    Filter items by fuzzy relevance against `fields_fn(item)`.
    When `preserve_order=False`, items are ordered from highest score to lowest.
    """
    q_norm = _normalize_text(query)
    item_list = list(items)
    if not q_norm:
        return item_list

    scored: list[tuple[float, int, T]] = []
    for idx, item in enumerate(item_list):
        score = fuzzy_score_fields(q_norm, fields_fn(item))
        if score >= min_score:
            scored.append((score, idx, item))

    if not preserve_order:
        scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [entry[2] for entry in scored]


STOCK_SORT_CHOICES = [
    ('', 'Best Match / Default'),
    ('price_asc', 'Price: Low to High'),
    ('price_desc', 'Price: High to Low'),
    ('total_price_asc', 'Price + GST: Low to High'),
    ('total_price_desc', 'Price + GST: High to Low'),
    ('stock_desc', 'Stock: High to Low'),
    ('stock_asc', 'Stock: Low to High'),
    ('moq_asc', 'Lowest MOQ First'),
    ('name_asc', 'Name: A to Z'),
    ('newest', 'Recently Updated'),
]


def apply_stock_filters_and_sort(
    qs,
    *,
    q: str = '',
    category: str = '',
    unit_type: str = '',
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    max_moq: int | None = None,
    in_stock_only: bool = False,
    low_only: bool = False,
    stock_state: str = '',
    sort: str = '',
):
    """Shared stock filtering, sorting, and fuzzy query evaluation across views & API."""
    if category:
        qs = qs.filter(category__iexact=category)
    if unit_type:
        qs = qs.filter(unit_type__iexact=unit_type)
    if min_price is not None:
        qs = qs.filter(price__gte=min_price)
    if max_price is not None:
        qs = qs.filter(price__lte=max_price)
    if max_moq is not None and max_moq >= 1:
        qs = qs.filter(min_order_quantity__lte=max_moq)

    effective_state = stock_state or ('low' if low_only else ('in_stock' if in_stock_only else ''))
    if effective_state == 'in_stock':
        qs = qs.filter(available_stock_count__gt=0)
    elif effective_state == 'low':
        qs = qs.filter(available_stock_count__lte=F('low_stock_threshold'))
    elif effective_state == 'out':
        qs = qs.filter(available_stock_count=0)

    order_map = {
        'price_asc': ('price', 'id'),
        'price_desc': ('-price', 'id'),
        'stock_desc': ('-available_stock_count', 'product_name'),
        'stock_asc': ('available_stock_count', 'product_name'),
        'moq_asc': ('min_order_quantity', 'price'),
        'name_asc': ('product_name', 'id'),
        'newest': ('-updated_at', '-id'),
    }

    if sort in ('total_price_asc', 'total_price_desc'):
        qs = qs.annotate(
            taxed_price=ExpressionWrapper(
                F('price') * (Decimal('1.00') + (F('gst_rate') / Decimal('100.00'))),
                output_field=DecimalField(max_digits=14, decimal_places=4),
            )
        ).order_by('taxed_price' if sort == 'total_price_asc' else '-taxed_price', 'id')
    elif sort in order_map:
        qs = qs.order_by(*order_map[sort])

    if not (q or '').strip():
        return qs

    return fuzzy_filter_and_rank(
        qs,
        q,
        lambda s: [
            s.product_name,
            s.sku,
            s.company_name,
            s.category,
            s.capacity,
            getattr(s.store, 'store_name', ''),
            getattr(s.store, 'business_category', ''),
            getattr(s.store, 'additional_categories', ''),
        ],
        preserve_order=bool(sort),
    )


ORDER_SORT_CHOICES = [
    ('-created_at', 'Newest First'),
    ('created_at', 'Oldest First'),
    ('total_desc', 'Order Amount: High to Low'),
    ('total_asc', 'Order Amount: Low to High'),
    ('due_desc', 'Balance Due: High to Low'),
]


def _order_searchable_fields(order) -> list[str]:
    fields = [
        order.short_id,
        str(order.order_id),
        getattr(order.store, 'store_name', ''),
        getattr(order.customer, 'display_name', ''),
        getattr(order.customer, 'username', ''),
        order.delivery_city,
        order.delivery_state,
        order.delivery_pincode,
    ]
    shipment = getattr(order, 'shipment', None)
    if shipment is not None:
        fields.extend([shipment.tracking_number, shipment.transport_company])
    for item in order.items.all():
        fields.append(item.product.product_name)
        fields.append(item.product.sku)
    return fields


def filter_and_sort_orders(
    qs,
    *,
    role: str,
    queue: str = '',
    q: str = '',
    status: str = '',
    payment_status: str = '',
    city: str = '',
    min_total: Decimal | None = None,
    max_total: Decimal | None = None,
    sort: str = '',
):
    """Build queue counts and apply queue, field, price, sort, and fuzzy filters on orders."""
    unpaid_q = ~Q(status='CANCELLED') & Q(total_price__gt=F('amount_paid') - F('delivery_fee'))

    if role == 'WHOLESALER':
        queue_defs = [
            ('', 'All Orders', qs.count()),
            ('pending_approval', 'Pending Approval', qs.filter(status='PENDING').count()),
            ('packing', 'Packing & Dispatch', qs.filter(status__in=['CONFIRMED', 'PACKED']).count()),
            ('in_transit', 'In Transit', qs.filter(status__in=['SHIPPED', 'IN_TRANSIT', 'OUT_FOR_DELIVERY']).count()),
            ('awaiting_confirm', 'Awaiting Confirmation', qs.filter(status='DELIVERED').count()),
            ('verify_payments', 'Verify Payments', qs.filter(payments__status='PENDING').distinct().count()),
            ('dues', 'Unsettled Dues', qs.filter(unpaid_q).count()),
        ]
        if queue == 'pending_approval':
            qs = qs.filter(status='PENDING')
        elif queue == 'packing':
            qs = qs.filter(status__in=['CONFIRMED', 'PACKED'])
        elif queue == 'in_transit':
            qs = qs.filter(status__in=['SHIPPED', 'IN_TRANSIT', 'OUT_FOR_DELIVERY'])
        elif queue == 'awaiting_confirm':
            qs = qs.filter(status='DELIVERED')
        elif queue == 'verify_payments':
            qs = qs.filter(payments__status='PENDING').distinct()
        elif queue == 'dues':
            qs = qs.filter(unpaid_q)
    else:
        queue_defs = [
            ('', 'All Orders', qs.count()),
            ('active', 'Active Orders', qs.exclude(status__in=['COMPLETED', 'CANCELLED']).count()),
            ('confirm_delivery', 'Confirm Delivery', qs.filter(status__in=['DELIVERED', 'OUT_FOR_DELIVERY']).count()),
            ('dues', 'Settle Dues', qs.filter(unpaid_q).count()),
            ('credit', 'Credit Orders', qs.filter(is_credit_order=True).exclude(status='CANCELLED').count()),
            ('completed', 'Completed', qs.filter(status='COMPLETED').count()),
            ('cancelled', 'Cancelled', qs.filter(status='CANCELLED').count()),
        ]
        if queue == 'active':
            qs = qs.exclude(status__in=['COMPLETED', 'CANCELLED'])
        elif queue == 'confirm_delivery':
            qs = qs.filter(status__in=['DELIVERED', 'OUT_FOR_DELIVERY'])
        elif queue == 'dues':
            qs = qs.filter(unpaid_q)
        elif queue == 'credit':
            qs = qs.filter(is_credit_order=True).exclude(status='CANCELLED')
        elif queue == 'completed':
            qs = qs.filter(status='COMPLETED')
        elif queue == 'cancelled':
            qs = qs.filter(status='CANCELLED')

    if status:
        qs = qs.filter(status=status)
    if payment_status:
        qs = qs.filter(payment_status=payment_status)
    if city:
        qs = qs.filter(delivery_city__icontains=city)

    qs = qs.annotate(
        grand_total_expr=ExpressionWrapper(
            F('total_price') + F('delivery_fee'),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        ),
        due_expr=Case(
            When(
                unpaid_q,
                then=ExpressionWrapper(
                    F('total_price') + F('delivery_fee') - F('amount_paid'),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                ),
            ),
            default=Value(Decimal('0.00')),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        ),
    )

    if min_total is not None:
        qs = qs.filter(grand_total_expr__gte=min_total)
    if max_total is not None:
        qs = qs.filter(grand_total_expr__lte=max_total)

    sort_map = {
        '-created_at': ('-created_at',),
        'created_at': ('created_at',),
        'total_desc': ('-grand_total_expr', '-created_at'),
        'total_asc': ('grand_total_expr', '-created_at'),
        'due_desc': ('-due_expr', '-created_at'),
    }
    if sort in sort_map:
        qs = qs.order_by(*sort_map[sort])

    if (q or '').strip():
        result = fuzzy_filter_and_rank(
            qs,
            q,
            _order_searchable_fields,
            preserve_order=bool(sort and sort != '-created_at'),
        )
    else:
        result = qs

    return result, queue_defs
