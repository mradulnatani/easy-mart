import csv
from decimal import Decimal, InvalidOperation
import json
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Case, Count, DecimalField, F, Q, Sum, Value, When
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework_simplejwt.tokens import RefreshToken

from .auth import (
    clear_jwt_cookies,
    jwt_login_required,
    retailer_required,
    safe_redirect_url,
    set_jwt_cookies,
    wholesaler_required,
)
from .models import (
    TRADE_CATEGORY_SUGGESTIONS,
    Cart,
    CartItem,
    Notification,
    Order,
    Paymentdetails,
    ProductAudit,
    ServiceArea,
    Shipment,
    Stock,
    StoreDetails,
    normalize_category_list,
)
from .qr import generate_qr_png, generate_qr_svg
from .recommendations import get_retailer_recommendations
from .search import (
    ORDER_SORT_CHOICES,
    STOCK_SORT_CHOICES,
    apply_stock_filters_and_sort,
    filter_and_sort_orders,
    fuzzy_filter_and_rank,
    parse_decimal_param,
    parse_int_param,
)
from .services import (
    BusinessRuleError,
    adjust_stock_quantity,
    apply_credit_to_order,
    bulk_adjust_stock_quantities,
    confirm_order_delivery,
    create_orders_from_cart,
    ensure_default_store_for_wholesaler,
    import_stock_spreadsheet,
    notify_previous_customers_new_product,
    recalculate_order_payments,
    record_payment,
    resolve_delivery_option,
    update_order_status,
    verify_payment,
)

User = get_user_model()


def _safe_slug(name: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', (name or 'shop').lower()).strip('-')
    return slug or 'shop'


def _resolve_trade_category(
    data,
    *,
    primary_key: str = 'business_category',
    custom_key: str = 'custom_business_category',
    default: str = '',
) -> str:
    """Resolve preset or custom trade category input cleanly."""
    selected = (data.get(primary_key) or '').strip()
    custom = (data.get(custom_key) or '').strip()
    if selected == '__custom__':
        return (custom or default)[:80]
    return (selected or custom or default)[:80]


def _get_trade_category_choices() -> list[str]:
    """Return preset categories merged with any custom categories registered across stores and inventory."""
    store_vals = StoreDetails.objects.values_list('business_category', 'additional_categories')
    stock_vals = Stock.objects.values_list('category', flat=True).distinct()
    user_vals = User.objects.exclude(business_category='').values_list('business_category', flat=True).distinct()
    extra = [v for pair in store_vals for v in pair if v] + list(stock_vals) + list(user_vals)
    return normalize_category_list(*TRADE_CATEGORY_SUGGESTIONS, *extra)


def _build_store_transport_options(store, city: str, state: str):
    """Build per-vehicle delivery options and resolved rates for a store and destination."""
    options = []
    rate_map = {}
    for mode_val, mode_label in ServiceArea.TransportModes.choices:
        fee, est_days, _ = resolve_delivery_option(
            store=store, city=city, state=state, transport_mode=mode_val
        )
        options.append({
            'mode': mode_val,
            'label': mode_label,
            'delivery_fee': fee,
            'estimated_days': est_days,
        })
        rate_map[mode_val] = {
            'fee': f'{fee:.2f}',
            'days': est_days,
            'label': mode_label,
        }

    clean_city = (city or '').strip()
    clean_state = (state or '').strip()
    preferred_area = (
        ServiceArea.objects.filter(
            store=store, city__iexact=clean_city, state__iexact=clean_state, is_active=True
        ).order_by('delivery_fee').first()
        or (
            ServiceArea.objects.filter(
                store=store, state__iexact=clean_state, city='', is_active=True
            ).order_by('delivery_fee').first()
            if clean_state
            else None
        )
        or ServiceArea.objects.filter(
            store=store, city='', state='', is_active=True
        ).order_by('delivery_fee').first()
    )
    default_mode = preferred_area.transport_mode if preferred_area else ServiceArea.TransportModes.TRUCK
    default_entry = rate_map.get(default_mode) or rate_map[ServiceArea.TransportModes.TRUCK]
    return options, rate_map, default_mode, Decimal(default_entry['fee']), default_entry['days']


def _csv_safe(value) -> str:
    """Prevent CSV/spreadsheet formula injection when opening exports in Excel."""
    text = str(value) if value is not None else ''
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def _is_rate_limited(
    request,
    scope: str,
    limit: int = 20,
    window: int = 300,
    increment: bool = True,
    reset: bool = False,
) -> bool:
    ip = (request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or 'unknown').split(',')[0].strip()
    key = f'ratelimit:{scope}:{ip}'
    if reset:
        cache.delete(key)
        return False
    count = cache.get(key, 0)
    if increment:
        count += 1
        cache.set(key, count, timeout=window)
        return count > limit
    return count >= limit


def _aggregate_order_totals(orders_qs) -> dict[str, Decimal]:
    """Compute billed, paid, and clamped non-negative due totals directly in SQL."""
    raw_due = F('total_price') + F('delivery_fee') - F('amount_paid')
    agg = orders_qs.aggregate(
        total_billed=Sum(F('total_price') + F('delivery_fee'), output_field=DecimalField(max_digits=14, decimal_places=2)),
        total_paid=Sum('amount_paid', output_field=DecimalField(max_digits=14, decimal_places=2)),
        total_due=Sum(
            Case(
                When(total_price__gt=F('amount_paid') - F('delivery_fee'), then=raw_due),
                default=Value(Decimal('0.00')),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        ),
    )
    return {
        'total_billed': (agg['total_billed'] or Decimal('0.00')).quantize(Decimal('0.01')),
        'total_paid': (agg['total_paid'] or Decimal('0.00')).quantize(Decimal('0.01')),
        'total_due': (agg['total_due'] or Decimal('0.00')).quantize(Decimal('0.01')),
    }


def home_view(request):
    if request.user.is_authenticated:
        if request.user.is_wholesaler:
            return redirect('wholesaler_dashboard')
        return redirect('retailer_dashboard')

    stores = StoreDetails.objects.prefetch_related('service_areas', 'stocks').order_by('-created_at')
    total_products = Stock.objects.filter(available_stock_count__gt=0).count()
    total_retailers = User.objects.filter(role=User.Roles.RETAILER, is_active=True).count()
    total_cities = (
        ServiceArea.objects.filter(is_active=True)
        .values('city', 'state')
        .distinct()
        .count()
    )
    store_cat_pairs = StoreDetails.objects.values_list('business_category', 'additional_categories')
    active_categories = normalize_category_list(
        *[val for pair in store_cat_pairs for val in pair if val],
        *Stock.objects.values_list('category', flat=True).distinct(),
    )
    if not active_categories:
        active_categories = list(TRADE_CATEGORY_SUGGESTIONS[:8])
    return render(
        request,
        'home.html',
        {
            'stores': stores,
            'total_stores': stores.count(),
            'total_products': total_products,
            'total_retailers': total_retailers,
            'total_cities': total_cities,
            'active_categories': active_categories,
        },
    )


def login_view(request):
    raw_next = request.GET.get('next') or request.POST.get('next') or ''
    next_url = safe_redirect_url(request, raw_next, fallback='')
    if request.user.is_authenticated and request.method == 'GET':
        return redirect(next_url or 'home')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        rate_scope = f'login:{username.lower()}'
        if _is_rate_limited(request, rate_scope, limit=10, window=300, increment=False):
            messages.error(request, 'Too many failed login attempts. Please wait a few minutes and try again.')
            return render(request, 'auth/login.html', {'next': next_url}, status=429)

        user = authenticate(username=username, password=password)
        if user is not None:
            _is_rate_limited(request, rate_scope, reset=True)
            target = next_url or ('wholesaler_dashboard' if user.is_wholesaler else 'retailer_dashboard')
            response = redirect(target)
            set_jwt_cookies(response, user)
            messages.success(request, f'Welcome back, {user.display_name}.')
            return response
        _is_rate_limited(request, rate_scope, limit=10, window=300, increment=True)
        messages.error(request, 'Invalid username or password.')

    return render(request, 'auth/login.html', {'next': next_url})


def register_view(request):
    raw_next = request.GET.get('next') or request.POST.get('next') or ''
    next_url = safe_redirect_url(request, raw_next, fallback='')
    if request.method == 'POST':
        if _is_rate_limited(request, 'register', limit=15, window=300):
            messages.error(request, 'Too many registration attempts. Please try again shortly.')
            return render(request, 'auth/register.html', {'next': next_url, 'form_data': request.POST}, status=429)
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')
        role = request.POST.get('role', User.Roles.RETAILER)
        business_name = request.POST.get('business_name', '').strip()
        business_category = _resolve_trade_category(request.POST)
        gst_number = request.POST.get('gst_number', '').strip()
        phone_number = request.POST.get('phone_number', '').strip()
        shipping_address = request.POST.get('shipping_address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        pin_code = request.POST.get('pin_code', '').strip()

        if role not in User.Roles.values:
            role = User.Roles.RETAILER

        error = None
        if not username or not password or not phone_number or not shipping_address:
            error = 'Username, password, phone number, and address are required.'
        elif password != confirm_password:
            error = 'Passwords do not match.'
        elif User.objects.filter(username__iexact=username).exists():
            error = 'Username is already taken.'
        elif email and User.objects.filter(email__iexact=email).exists():
            error = 'Email is already registered.'

        if error:
            messages.error(request, error)
            return render(
                request,
                'auth/register.html',
                {
                    'next': next_url,
                    'form_data': request.POST,
                    'trade_categories': _get_trade_category_choices(),
                },
            )

        user = User(
            username=username,
            email=email,
            role=role,
            business_name=business_name,
            business_category=business_category,
            gst_number=gst_number,
            phone_number=phone_number,
            shipping_address=shipping_address,
            city=city,
            state=state,
            pin_code=pin_code,
        )
        user.set_password(password)
        user.save()
        if user.is_wholesaler:
            ensure_default_store_for_wholesaler(user)

        target = next_url or ('wholesaler_dashboard' if user.is_wholesaler else 'retailer_dashboard')
        response = redirect(target)
        set_jwt_cookies(response, user)
        messages.success(request, 'Account created and authenticated via JWT.')
        return response

    initial_role = request.GET.get('role', '').strip().upper()
    form_data = {'role': initial_role} if initial_role in User.Roles.values else {}
    return render(
        request,
        'auth/register.html',
        {
            'next': next_url,
            'form_data': form_data,
            'trade_categories': _get_trade_category_choices(),
        },
    )


def logout_view(request):
    raw_refresh = request.COOKIES.get(settings.JWT_COOKIE_REFRESH)
    if raw_refresh:
        try:
            RefreshToken(raw_refresh).blacklist()
        except Exception:
            pass
    response = redirect('login_page')
    clear_jwt_cookies(response)
    messages.info(request, 'You have been logged out.')
    return response


@jwt_login_required
def profile_view(request):
    if request.method == 'POST':
        user = request.user
        user.business_name = request.POST.get('business_name', '').strip()
        user.business_category = request.POST.get('business_category', '').strip()[:80]
        user.gst_number = request.POST.get('gst_number', '').strip()
        user.phone_number = request.POST.get('phone_number', user.phone_number).strip()
        user.shipping_address = request.POST.get('shipping_address', user.shipping_address).strip()
        user.city = request.POST.get('city', '').strip()
        user.state = request.POST.get('state', '').strip()
        user.pin_code = request.POST.get('pin_code', '').strip()
        user.email = request.POST.get('email', user.email).strip()
        user.save()
        messages.success(request, 'Profile updated.')
        return redirect('profile_page')
    return render(
        request,
        'auth/profile.html',
        {'trade_categories': _get_trade_category_choices()},
    )


# ---------------------------------------------------------------------------
# Public / QR-Scanned Wholesaler Storefront
# ---------------------------------------------------------------------------

def shop_products_view(request, store_id):
    """Target URL encoded in the wholesaler's shop QR code."""
    store = get_object_or_404(
        StoreDetails.objects.select_related('owner').prefetch_related('service_areas'),
        store_id=store_id,
    )
    all_store_stocks = Stock.objects.filter(store=store).select_related('store')
    q = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    unit_type = request.GET.get('unit_type', '').strip()
    min_price = parse_decimal_param(request.GET.get('min_price'))
    max_price = parse_decimal_param(request.GET.get('max_price'))
    in_stock_only = request.GET.get('in_stock') == '1'
    sort = request.GET.get('sort', '').strip()

    products = apply_stock_filters_and_sort(
        all_store_stocks,
        q=q,
        category=category,
        unit_type=unit_type,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        sort=sort,
    )

    categories = (
        Stock.objects.filter(store=store)
        .values_list('category', flat=True)
        .distinct()
        .order_by('category')
    )
    search_suggestions = list(
        dict.fromkeys(
            v for pair in all_store_stocks.values_list('product_name', 'company_name', 'category')[:120]
            for v in pair if v
        )
    )[:40]
    service_areas = store.service_areas.filter(is_active=True)

    return render(
        request,
        'shop/store_products.html',
        {
            'store': store,
            'products': products,
            'categories': categories,
            'unit_types': Stock.UnitTypes.choices,
            'sort_choices': STOCK_SORT_CHOICES,
            'service_areas': service_areas,
            'search_suggestions': search_suggestions,
            'q': q,
            'selected_category': category,
            'selected_unit': unit_type,
            'min_price': request.GET.get('min_price', '').strip(),
            'max_price': request.GET.get('max_price', '').strip(),
            'in_stock_only': in_stock_only,
            'sort': sort,
            'has_active_filters': any([q, category, unit_type, min_price is not None, max_price is not None, in_stock_only, sort]),
        },
    )


# ---------------------------------------------------------------------------
# Wholesaler Portal
# ---------------------------------------------------------------------------

@wholesaler_required
def wholesaler_dashboard(request):
    ensure_default_store_for_wholesaler(request.user)
    stores = StoreDetails.objects.filter(owner=request.user).prefetch_related('service_areas')
    stocks = Stock.objects.filter(store__owner=request.user)
    orders = Order.objects.filter(store__owner=request.user).select_related('customer', 'store', 'shipment')
    payments = Paymentdetails.objects.filter(order__store__owner=request.user)

    low_stock_items = stocks.filter(available_stock_count__lte=F('low_stock_threshold')).order_by('available_stock_count')[:8]
    pending_orders = orders.filter(status__in=[Order.OrderStatus.PENDING, Order.OrderStatus.CONFIRMED, Order.OrderStatus.PACKED])
    in_transit_orders = orders.filter(status__in=[Order.OrderStatus.SHIPPED, Order.OrderStatus.IN_TRANSIT, Order.OrderStatus.OUT_FOR_DELIVERY])

    active_orders = orders.exclude(status=Order.OrderStatus.CANCELLED)
    totals = _aggregate_order_totals(active_orders)
    total_collected = totals['total_paid']
    total_receivable = totals['total_due']

    pending_verifications = payments.filter(status=Paymentdetails.VerificationStatus.PENDING).count()
    unread_notifications = Notification.objects.filter(recipient=request.user, is_read=False)[:5]

    return render(
        request,
        'wholesaler/dashboard.html',
        {
            'stores': stores,
            'total_products': stocks.count(),
            'low_stock_count': stocks.filter(available_stock_count__lte=F('low_stock_threshold')).count(),
            'low_stock_items': low_stock_items,
            'pending_orders_count': pending_orders.count(),
            'in_transit_count': in_transit_orders.count(),
            'total_collected': total_collected,
            'total_receivable': total_receivable,
            'pending_verifications': pending_verifications,
            'recent_orders': orders[:8],
            'unread_notifications': unread_notifications,
        },
    )


@wholesaler_required
def wholesaler_stores_view(request):
    ensure_default_store_for_wholesaler(request.user)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'create_store':
            store_name = request.POST.get('store_name', '').strip()
            store_address = request.POST.get('store_address', '').strip()
            city = request.POST.get('city', '').strip()
            state = request.POST.get('state', '').strip()
            pin_code = request.POST.get('pin_code', '').strip()
            phone_number = request.POST.get('phone_number', '').strip()
            business_category = _resolve_trade_category(
                request.POST,
                default=(getattr(request.user, 'business_category', '') or 'General Wholesale'),
            )
            additional_categories = ', '.join(
                normalize_category_list(request.POST.get('additional_categories', ''))
            )[:255]

            if not store_name or not store_address or not pin_code:
                messages.error(request, 'Store name, address, and PIN code are required.')
            else:
                StoreDetails.objects.create(
                    store_name=store_name,
                    business_category=business_category,
                    additional_categories=additional_categories,
                    store_address=store_address,
                    city=city,
                    state=state,
                    pin_code=pin_code,
                    phone_number=phone_number,
                    owner=request.user,
                )
                messages.success(request, f'Store "{store_name}" registered under {business_category}.')
            return redirect('wholesaler_stores')

        if action == 'update_store_categories':
            store = get_object_or_404(StoreDetails, store_id=request.POST.get('store_id'), owner=request.user)
            primary_cat = _resolve_trade_category(request.POST, default=store.business_category or 'General Wholesale')
            additional_cats = ', '.join(
                c for c in normalize_category_list(request.POST.get('additional_categories', ''))
                if c.lower() != primary_cat.lower()
            )[:255]
            store.business_category = primary_cat
            store.additional_categories = additional_cats
            store.save(update_fields=['business_category', 'additional_categories'])
            messages.success(request, f'Updated trade categories for "{store.store_name}".')
            return redirect('wholesaler_stores')

        if action == 'add_service_area':
            store = get_object_or_404(StoreDetails, store_id=request.POST.get('store_id'), owner=request.user)
            state = request.POST.get('state', '').strip()
            city = request.POST.get('city', '').strip()
            pin_code = request.POST.get('pin_code', '').strip()
            transport_mode = request.POST.get('transport_mode', ServiceArea.TransportModes.TRUCK).strip()
            if transport_mode not in ServiceArea.TransportModes.values:
                transport_mode = ServiceArea.TransportModes.TRUCK
            try:
                estimated_days = max(1, int(request.POST.get('estimated_days') or 2))
                delivery_fee = Decimal(request.POST.get('delivery_fee') or '0.00')
            except (ValueError, InvalidOperation):
                messages.error(request, 'Please enter valid numbers for estimated days and delivery fee.')
                return redirect('wholesaler_stores')
            if delivery_fee < Decimal('0.00'):
                messages.error(request, 'Delivery fee cannot be negative.')
                return redirect('wholesaler_stores')

            ServiceArea.objects.update_or_create(
                store=store,
                state=state,
                city=city,
                transport_mode=transport_mode,
                defaults={
                    'pin_code': pin_code,
                    'estimated_days': estimated_days,
                    'delivery_fee': delivery_fee,
                    'is_active': True,
                },
            )
            mode_label = dict(ServiceArea.TransportModes.choices).get(transport_mode, transport_mode)
            scope = ', '.join(part for part in (city, state) if part) or 'All destinations (default rate)'
            messages.success(request, f'Saved {mode_label} delivery rate for {scope}.')
            return redirect('wholesaler_stores')

        if action == 'toggle_service_area':
            area = get_object_or_404(ServiceArea, pk=request.POST.get('area_id'), store__owner=request.user)
            area.is_active = not area.is_active
            area.save(update_fields=['is_active'])
            return redirect('wholesaler_stores')

    stores = StoreDetails.objects.filter(owner=request.user).prefetch_related('service_areas')
    store_cards = []
    for s in stores:
        shop_url = request.build_absolute_uri(reverse('shop_products', kwargs={'store_id': s.store_id}))
        store_cards.append({'store': s, 'shop_url': shop_url})

    return render(
        request,
        'wholesaler/stores.html',
        {
            'store_cards': store_cards,
            'transport_modes': ServiceArea.TransportModes.choices,
            'trade_categories': _get_trade_category_choices(),
        },
    )


@wholesaler_required
def wholesaler_store_qr_view(request, store_id):
    store = get_object_or_404(StoreDetails, store_id=store_id, owner=request.user)
    shop_url = request.build_absolute_uri(reverse('shop_products', kwargs={'store_id': store.store_id}))
    qr_svg = generate_qr_svg(shop_url, box_size=7, border=3)
    return render(
        request,
        'wholesaler/store_qr.html',
        {
            'store': store,
            'shop_url': shop_url,
            'qr_svg': qr_svg,
        },
    )


@wholesaler_required
def wholesaler_store_qr_download(request, store_id):
    store = get_object_or_404(StoreDetails, store_id=store_id, owner=request.user)
    shop_url = request.build_absolute_uri(reverse('shop_products', kwargs={'store_id': store.store_id}))
    fmt = request.GET.get('format', 'png').lower()
    slug = _safe_slug(store.store_name)

    if fmt == 'svg':
        svg_data = generate_qr_svg(shop_url, box_size=10, border=4)
        response = HttpResponse(svg_data, content_type='image/svg+xml')
        response['Content-Disposition'] = f'attachment; filename="{slug}-shop-qr.svg"'
        return response

    png_bytes = generate_qr_png(shop_url, box_size=12, border=4)
    response = HttpResponse(png_bytes, content_type='image/png')
    response['Content-Disposition'] = f'attachment; filename="{slug}-shop-qr.png"'
    return response


def _resolve_wholesaler_store(request):
    store_id = (request.POST.get('store_id') or '').strip()
    if store_id:
        try:
            store = StoreDetails.objects.filter(store_id=store_id, owner=request.user).first()
            if store:
                return store
        except Exception:
            pass
    return StoreDetails.objects.filter(owner=request.user).first() or ensure_default_store_for_wholesaler(request.user)


@wholesaler_required
def wholesaler_inventory_view(request):
    ensure_default_store_for_wholesaler(request.user)
    stores = StoreDetails.objects.filter(owner=request.user)
    if request.method == 'POST':
        action = request.POST.get('action')
        redirect_target = safe_redirect_url(request, request.POST.get('next', ''), fallback='') or 'wholesaler_inventory'

        if action == 'add_product':
            store = _resolve_wholesaler_store(request)
            if not store:
                messages.error(request, 'Please register a wholesale store first.')
                return redirect('wholesaler_stores')
            try:
                qty = int(request.POST.get('available_stock_count') or 0)
                price = Decimal(request.POST.get('price') or '0')
                gst_rate = Decimal(request.POST.get('gst_rate') or '0')
                moq = int(request.POST.get('min_order_quantity') or 1)
                threshold = int(request.POST.get('low_stock_threshold') or 10)
            except Exception:
                messages.error(request, 'Invalid numeric values provided.')
                return redirect(redirect_target)

            product = Stock.objects.create(
                store=store,
                sku=request.POST.get('sku', '').strip(),
                product_name=request.POST.get('product_name', '').strip(),
                category=request.POST.get('category', 'General').strip(),
                company_name=request.POST.get('company_name', '').strip(),
                capacity=request.POST.get('capacity', '').strip(),
                unit_type=request.POST.get('unit_type', Stock.UnitTypes.BOX),
                min_order_quantity=moq,
                price=price,
                gst_rate=gst_rate,
                available_stock_count=qty,
                low_stock_threshold=threshold,
            )
            ProductAudit.objects.create(
                product=product,
                changed_by=request.user,
                old_quantity=0,
                new_quantity=qty,
                reason=ProductAudit.ReasonClass.STOCK_RESTOCK,
                notes='Initial product entry',
            )
            notify_previous_customers_new_product(store=store, products=[product])
            messages.success(request, f'Added "{product.product_name}".')
            return redirect(redirect_target)

        if action == 'adjust_stock':
            product = get_object_or_404(Stock, pk=request.POST.get('product_id'), store__owner=request.user)
            try:
                new_qty = int(request.POST.get('new_quantity'))
                reason = request.POST.get('reason', ProductAudit.ReasonClass.STOCK_RESTOCK)
                notes = request.POST.get('notes', '').strip()
                adjust_stock_quantity(
                    stock=product,
                    new_quantity=new_qty,
                    user=request.user,
                    reason=reason,
                    notes=notes or 'Manual dashboard update',
                    notify_on_restock=True,
                )
                messages.success(request, f'Updated stock for {product.product_name} to {new_qty}.')
            except (ValueError, BusinessRuleError) as exc:
                messages.error(request, str(exc))
            return redirect(redirect_target)

        if action == 'bulk_adjust_stock':
            product_ids = request.POST.getlist('product_ids')
            updates = []
            try:
                for raw_id in product_ids:
                    pid = int(raw_id)
                    raw_qty = request.POST.get(f'qty_{pid}')
                    if raw_qty is None or raw_qty == '':
                        continue
                    new_qty = int(raw_qty)
                    reason = request.POST.get(f'reason_{pid}', ProductAudit.ReasonClass.STOCK_RESTOCK)
                    notes = request.POST.get(f'notes_{pid}', '').strip()
                    updates.append((pid, new_qty, reason, notes))
                updated_count = bulk_adjust_stock_quantities(updates=updates, user=request.user)
                if updated_count:
                    messages.success(request, f'Updated stock for {updated_count} product(s).')
                else:
                    messages.info(request, 'No stock quantities were changed.')
            except (ValueError, BusinessRuleError) as exc:
                messages.error(request, str(exc))
            return redirect(redirect_target)

        if action in ('upload_csv', 'upload_spreadsheet'):
            store = _resolve_wholesaler_store(request)
            if not store:
                messages.error(request, 'Please register a wholesale store first.')
                return redirect('wholesaler_stores')
            upload_file = request.FILES.get('file')
            fname = upload_file.name.lower() if upload_file else ''
            if not upload_file or not (fname.endswith('.csv') or fname.endswith('.xlsx')):
                messages.error(request, 'Please select a valid .csv or .xlsx Excel file.')
                return redirect(redirect_target)
            try:
                res = import_stock_spreadsheet(upload_file=upload_file, store=store, user=request.user)
                messages.success(request, f"Spreadsheet imported: {res['created']} created, {res['updated']} updated.")
            except BusinessRuleError as exc:
                messages.error(request, f'Spreadsheet import failed: {exc}')
            return redirect(redirect_target)

    all_stocks = Stock.objects.filter(store__owner=request.user).select_related('store')
    q = request.GET.get('q', '').strip()
    store_filter = request.GET.get('store_id', '').strip()
    category = request.GET.get('category', '').strip()
    unit_type = request.GET.get('unit_type', '').strip()
    min_price = parse_decimal_param(request.GET.get('min_price'))
    max_price = parse_decimal_param(request.GET.get('max_price'))
    stock_state = request.GET.get('stock_state', '').strip()
    low_only = request.GET.get('low_only') == '1'
    if not stock_state and low_only:
        stock_state = 'low'
    sort = request.GET.get('sort', '').strip()

    filtered_qs = all_stocks
    if store_filter:
        filtered_qs = filtered_qs.filter(store__store_id=store_filter)

    stocks = apply_stock_filters_and_sort(
        filtered_qs,
        q=q,
        category=category,
        unit_type=unit_type,
        min_price=min_price,
        max_price=max_price,
        low_only=low_only,
        stock_state=stock_state,
        sort=sort,
    )
    categories = (
        all_stocks.values_list('category', flat=True).distinct().order_by('category')
    )
    search_suggestions = list(
        dict.fromkeys(
            v for pair in all_stocks.values_list('product_name', 'sku', 'company_name')[:120]
            for v in pair if v
        )
    )[:40]

    return render(
        request,
        'wholesaler/inventory.html',
        {
            'stores': stores,
            'stocks': stocks,
            'categories': categories,
            'category_suggestions': _get_trade_category_choices(),
            'unit_types': Stock.UnitTypes.choices,
            'sort_choices': STOCK_SORT_CHOICES,
            'search_suggestions': search_suggestions,
            'audit_reasons': [
                (ProductAudit.ReasonClass.STOCK_RESTOCK, 'Stock Restock'),
                (ProductAudit.ReasonClass.DISCREPANCY_CORRECTION, 'Discrepancy Correction'),
                (ProductAudit.ReasonClass.DAMAGED_GOODS, 'Damaged Goods'),
            ],
            'q': q,
            'store_filter': store_filter,
            'category': category,
            'selected_unit': unit_type,
            'min_price': request.GET.get('min_price', '').strip(),
            'max_price': request.GET.get('max_price', '').strip(),
            'stock_state': stock_state,
            'low_only': low_only,
            'sort': sort,
            'has_active_filters': any([q, store_filter, category, unit_type, min_price is not None, max_price is not None, stock_state, low_only, sort]),
        },
    )


@wholesaler_required
def wholesaler_inventory_export_csv(request):
    stocks = Stock.objects.filter(store__owner=request.user).select_related('store')
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="easymart-inventory.csv"'
    writer = csv.writer(response)
    writer.writerow([
        'sku', 'product_name', 'category', 'company_name', 'capacity',
        'unit_type', 'min_order_quantity', 'price', 'gst_rate',
        'available_stock_count', 'low_stock_threshold', 'store_name',
    ])
    for s in stocks:
        writer.writerow([
            _csv_safe(s.sku),
            _csv_safe(s.product_name),
            _csv_safe(s.category),
            _csv_safe(s.company_name),
            _csv_safe(s.capacity),
            _csv_safe(s.unit_type),
            s.min_order_quantity,
            s.price,
            s.gst_rate,
            s.available_stock_count,
            s.low_stock_threshold,
            _csv_safe(s.store.store_name),
        ])
    return response


@wholesaler_required
def wholesaler_audit_log_view(request):
    audits = ProductAudit.objects.filter(product__store__owner=request.user).select_related(
        'product', 'product__store', 'changed_by', 'order'
    )[:200]
    return render(request, 'wholesaler/audit_log.html', {'audits': audits})


@wholesaler_required
def wholesaler_orders_view(request):
    base_orders = (
        Order.objects.filter(store__owner=request.user)
        .select_related('customer', 'store', 'shipment')
        .prefetch_related('items__product')
    )
    q = request.GET.get('q', '').strip()
    queue = request.GET.get('queue', '').strip()
    status_filter = request.GET.get('status', '').strip()
    city_filter = request.GET.get('city', '').strip()
    payment_filter = request.GET.get('payment_status', '').strip()
    min_total = parse_decimal_param(request.GET.get('min_total'))
    max_total = parse_decimal_param(request.GET.get('max_total'))
    sort = request.GET.get('sort', '').strip()

    orders, queue_tabs = filter_and_sort_orders(
        base_orders,
        role='WHOLESALER',
        queue=queue,
        q=q,
        status=status_filter,
        payment_status=payment_filter,
        city=city_filter,
        min_total=min_total,
        max_total=max_total,
        sort=sort,
    )

    return render(
        request,
        'wholesaler/orders.html',
        {
            'orders': orders,
            'queue_tabs': queue_tabs,
            'queue': queue,
            'q': q,
            'status_choices': Order.OrderStatus.choices,
            'payment_choices': Order.PaymentStatus.choices,
            'sort_choices': ORDER_SORT_CHOICES,
            'status_filter': status_filter,
            'city_filter': city_filter,
            'payment_filter': payment_filter,
            'min_total': request.GET.get('min_total', '').strip(),
            'max_total': request.GET.get('max_total', '').strip(),
            'sort': sort,
            'has_active_filters': any([q, queue, status_filter, city_filter, payment_filter, min_total is not None, max_total is not None, sort]),
        },
    )


@wholesaler_required
def wholesaler_order_detail_view(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related('store', 'customer', 'shipment').prefetch_related(
            'items__product', 'status_logs__changed_by', 'payments'
        ),
        order_id=order_id,
        store__owner=request.user,
    )
    shipment, _ = Shipment.objects.get_or_create(order=order)

    if request.method == 'POST':
        action = request.POST.get('action')
        if order.status in (Order.OrderStatus.COMPLETED, Order.OrderStatus.CANCELLED):
            if action in ('record_payment', 'verify_payment') and order.can_manage_payments:
                pass
            else:
                messages.error(request, 'Completed and cancelled orders are read-only.')
                return redirect('wholesaler_order_detail', order_id=order.order_id)
        if action == 'update_status':
            new_status = request.POST.get('status')
            remarks = request.POST.get('remarks', '').strip()
            location_city = request.POST.get('location_city', '').strip()
            try:
                update_order_status(
                    order=order,
                    new_status=new_status,
                    user=request.user,
                    remarks=remarks,
                    location_city=location_city,
                )
                messages.success(request, f'Order updated to {order.get_status_display() if order.status == new_status else new_status}.')
            except BusinessRuleError as exc:
                messages.error(request, str(exc))
            return redirect('wholesaler_order_detail', order_id=order.order_id)

        if action == 'update_shipment':
            raw_est_date = request.POST.get('estimated_delivery_date', '').strip()
            parsed_est_date = None
            if raw_est_date:
                parsed_est_date = parse_date(raw_est_date)
                if parsed_est_date is None:
                    messages.error(request, 'Please enter a valid estimated delivery date (YYYY-MM-DD).')
                    return redirect('wholesaler_order_detail', order_id=order.order_id)
                if parsed_est_date < timezone.localdate():
                    messages.error(request, 'Estimated delivery date cannot be in the past.')
                    return redirect('wholesaler_order_detail', order_id=order.order_id)

            prev_mode = shipment.transport_mode
            posted_mode = request.POST.get('transport_mode', '').strip()
            if posted_mode:
                if posted_mode not in ServiceArea.TransportModes.values:
                    messages.error(request, 'Invalid transport vehicle mode selected.')
                    return redirect('wholesaler_order_detail', order_id=order.order_id)
                shipment.transport_mode = posted_mode

            raw_delivery_fee = request.POST.get('delivery_fee', '').strip()
            new_delivery_fee = None
            if raw_delivery_fee:
                try:
                    new_delivery_fee = Decimal(raw_delivery_fee)
                except InvalidOperation:
                    messages.error(request, 'Please enter a valid delivery fee amount.')
                    return redirect('wholesaler_order_detail', order_id=order.order_id)
                if new_delivery_fee < Decimal('0.00'):
                    messages.error(request, 'Delivery fee cannot be negative.')
                    return redirect('wholesaler_order_detail', order_id=order.order_id)
            elif posted_mode and posted_mode != prev_mode:
                new_delivery_fee, _, _ = resolve_delivery_option(
                    store=order.store,
                    city=order.delivery_city,
                    state=order.delivery_state,
                    transport_mode=shipment.transport_mode,
                )

            with transaction.atomic():
                shipment.tracking_number = request.POST.get('tracking_number', '').strip()
                shipment.transport_company = request.POST.get('transport_company', '').strip()
                shipment.driver_name = request.POST.get('driver_name', '').strip()
                shipment.driver_phone = request.POST.get('driver_phone', '').strip()
                shipment.vehicle_number = request.POST.get('vehicle_number', '').strip()
                shipment.current_city = request.POST.get('current_city', '').strip()
                shipment.current_state = request.POST.get('current_state', '').strip()
                shipment.estimated_delivery_date = parsed_est_date
                shipment.delivery_notes = request.POST.get('delivery_notes', '').strip()
                shipment.save()

                if new_delivery_fee is not None and new_delivery_fee != order.delivery_fee:
                    order.delivery_fee = new_delivery_fee
                    order.save(update_fields=['delivery_fee'])
                    recalculate_order_payments(order)

            messages.success(request, 'Delivery & shipment details saved.')
            return redirect('wholesaler_order_detail', order_id=order.order_id)

        if action == 'record_payment':
            try:
                amount = Decimal(request.POST.get('amount') or '0')
                record_payment(
                    order=order,
                    retailer=order.customer,
                    amount=amount,
                    payment_method=request.POST.get('payment_method', Paymentdetails.PaymentMethod.CASH),
                    reference_number=request.POST.get('reference_number', '').strip(),
                    notes=request.POST.get('notes', '').strip(),
                    recorded_by=request.user,
                    auto_verify=True,
                )
                messages.success(request, f'Recorded verified payment of {amount}.')
            except Exception as exc:
                messages.error(request, str(exc))
            return redirect('wholesaler_order_detail', order_id=order.order_id)

        if action == 'verify_payment':
            payment = get_object_or_404(Paymentdetails, payment_id=request.POST.get('payment_id'), order=order)
            approved = request.POST.get('decision') == 'approve'
            try:
                verify_payment(payment=payment, wholesaler=request.user, approved=approved)
                messages.success(request, 'Payment verification updated.')
            except BusinessRuleError as exc:
                messages.error(request, str(exc))
            return redirect('wholesaler_order_detail', order_id=order.order_id)

    wholesaler_status_choices = [
        (val, label) for val, label in Order.OrderStatus.choices
        if val != Order.OrderStatus.COMPLETED
    ]
    _, vehicle_rate_map, _, _, _ = _build_store_transport_options(
        order.store, order.delivery_city, order.delivery_state
    )
    return render(
        request,
        'wholesaler/order_detail.html',
        {
            'order': order,
            'shipment': shipment,
            'today': timezone.localdate(),
            'status_choices': wholesaler_status_choices,
            'transport_modes': ServiceArea.TransportModes.choices,
            'vehicle_rates_json': json.dumps(vehicle_rate_map),
            'payment_methods': [
                (val, label) for val, label in Paymentdetails.PaymentMethod.choices
                if val != Paymentdetails.PaymentMethod.CREDIT
            ],
        },
    )


@wholesaler_required
def wholesaler_payments_view(request):
    if request.method == 'POST':
        payment = get_object_or_404(
            Paymentdetails,
            payment_id=request.POST.get('payment_id'),
            order__store__owner=request.user,
        )
        approved = request.POST.get('decision') == 'approve'
        try:
            verify_payment(payment=payment, wholesaler=request.user, approved=approved)
            messages.success(request, 'Payment status updated.')
        except BusinessRuleError as exc:
            messages.error(request, str(exc))
        return redirect('wholesaler_payments')

    payments = Paymentdetails.objects.filter(order__store__owner=request.user).select_related(
        'order', 'retailer', 'order__store'
    )
    active_orders = Order.objects.filter(store__owner=request.user).exclude(status=Order.OrderStatus.CANCELLED).select_related('customer')

    ledger_map = {}
    for order in active_orders:
        cid = order.customer_id
        if cid not in ledger_map:
            ledger_map[cid] = {
                'retailer': order.customer,
                'orders_count': 0,
                'total_billed': Decimal('0.00'),
                'total_paid': Decimal('0.00'),
                'balance_due': Decimal('0.00'),
            }
        entry = ledger_map[cid]
        entry['orders_count'] += 1
        entry['total_billed'] += order.grand_total
        entry['total_paid'] += order.amount_paid
        entry['balance_due'] += order.balance_due

    return render(
        request,
        'wholesaler/payments.html',
        {
            'payments': payments,
            'retailer_ledger': list(ledger_map.values()),
        },
    )


# ---------------------------------------------------------------------------
# Retailer Portal
# ---------------------------------------------------------------------------

@retailer_required
def retailer_dashboard(request):
    orders = Order.objects.filter(customer=request.user).select_related('store', 'shipment')
    active_orders = orders.exclude(status=Order.OrderStatus.CANCELLED)
    total_due = _aggregate_order_totals(active_orders)['total_due']
    in_transit = orders.filter(
        status__in=[
            Order.OrderStatus.SHIPPED,
            Order.OrderStatus.IN_TRANSIT,
            Order.OrderStatus.OUT_FOR_DELIVERY,
        ]
    ).count()

    stores = StoreDetails.objects.prefetch_related('service_areas', 'stocks').order_by('-created_at')
    unread_notifications = Notification.objects.filter(recipient=request.user, is_read=False)[:5]
    recommendations = get_retailer_recommendations(request.user, limit=6)
    return render(
        request,
        'retailer/dashboard.html',
        {
            'recent_orders': orders[:6],
            'total_orders': orders.count(),
            'in_transit_count': in_transit,
            'total_due': total_due,
            'stores': stores,
            'unread_notifications': unread_notifications,
            'recommendations': recommendations,
        },
    )


@retailer_required
def retailer_shops_view(request):
    stores = (
        StoreDetails.objects.select_related('owner')
        .prefetch_related('service_areas', 'stocks')
        .annotate(
            product_cnt=Count('stocks', distinct=True),
            in_stock_cnt=Count('stocks', filter=Q(stocks__available_stock_count__gt=0), distinct=True),
        )
        .order_by('-created_at')
    )
    q = request.GET.get('q', '').strip()
    city = request.GET.get('city', '').strip()
    state = request.GET.get('state', '').strip()
    category = request.GET.get('category', '').strip()
    has_stock = request.GET.get('has_stock') == '1'
    sort = request.GET.get('sort', '').strip()

    if city:
        stores = stores.filter(
            Q(city__icontains=city) | Q(service_areas__city__icontains=city, service_areas__is_active=True)
        ).distinct()
    if state:
        stores = stores.filter(
            Q(state__icontains=state) | Q(service_areas__state__icontains=state, service_areas__is_active=True)
        ).distinct()
    if category:
        stores = stores.filter(
            Q(business_category__icontains=category)
            | Q(additional_categories__icontains=category)
            | Q(stocks__category__icontains=category)
        ).distinct()
    if has_stock:
        stores = stores.filter(in_stock_cnt__gt=0)

    if sort == 'name_asc':
        stores = stores.order_by('store_name')
    elif sort == 'products_desc':
        stores = stores.order_by('-product_cnt', 'store_name')
    elif sort == 'newest':
        stores = stores.order_by('-created_at')

    if q:
        stores = fuzzy_filter_and_rank(
            stores,
            q,
            lambda s: [
                s.store_name,
                s.business_category,
                s.additional_categories,
                getattr(s.owner, 'display_name', ''),
                getattr(s.owner, 'username', ''),
                s.city,
                s.state,
                s.pin_code,
                *[st.category for st in s.stocks.all()],
                *[a.city for a in s.service_areas.all() if a.is_active],
            ],
            preserve_order=bool(sort),
        )

    store_cat_pairs = StoreDetails.objects.values_list('business_category', 'additional_categories')
    shop_categories = normalize_category_list(
        *[val for pair in store_cat_pairs for val in pair if val],
        *Stock.objects.values_list('category', flat=True).distinct(),
        *TRADE_CATEGORY_SUGGESTIONS,
    )

    return render(
        request,
        'retailer/shops.html',
        {
            'stores': stores,
            'categories': shop_categories,
            'q': q,
            'city': city,
            'state': state,
            'category': category,
            'has_stock': has_stock,
            'sort': sort,
            'has_active_filters': any([q, city, state, category, has_stock, sort]),
        },
    )


@retailer_required
def retailer_catalog_view(request):
    products = Stock.objects.select_related('store').prefetch_related('store__service_areas')
    q = request.GET.get('q', '').strip()
    city = request.GET.get('city', '').strip()
    state = request.GET.get('state', '').strip()
    store_id = request.GET.get('store_id', '').strip()
    category = request.GET.get('category', '').strip()
    unit_type = request.GET.get('unit_type', '').strip()
    min_price = parse_decimal_param(request.GET.get('min_price'))
    max_price = parse_decimal_param(request.GET.get('max_price'))
    max_moq = parse_int_param(request.GET.get('max_moq'))
    in_stock_only = request.GET.get('in_stock') == '1'
    sort = request.GET.get('sort', '').strip()

    if city:
        products = products.filter(
            Q(store__city__icontains=city)
            | Q(store__service_areas__city__icontains=city, store__service_areas__is_active=True)
        ).distinct()
    if state:
        products = products.filter(
            Q(store__state__icontains=state)
            | Q(store__service_areas__state__icontains=state, store__service_areas__is_active=True)
        ).distinct()
    if store_id:
        products = products.filter(store__store_id=store_id)

    products = apply_stock_filters_and_sort(
        products,
        q=q,
        category=category,
        unit_type=unit_type,
        min_price=min_price,
        max_price=max_price,
        max_moq=max_moq,
        in_stock_only=in_stock_only,
        sort=sort,
    )

    stores = StoreDetails.objects.all().order_by('store_name')
    categories = Stock.objects.values_list('category', flat=True).distinct().order_by('category')
    search_suggestions = list(
        dict.fromkeys(
            v for pair in Stock.objects.values_list('product_name', 'company_name', 'category')[:120]
            for v in pair if v
        )
    )[:40]
    has_active_filters = any([
        q, city, state, store_id, category, unit_type,
        min_price is not None, max_price is not None, max_moq is not None,
        in_stock_only, sort,
    ])
    recommendations = [] if has_active_filters else get_retailer_recommendations(request.user, limit=4)

    return render(
        request,
        'retailer/catalog.html',
        {
            'products': products,
            'stores': stores,
            'categories': categories,
            'unit_types': Stock.UnitTypes.choices,
            'sort_choices': STOCK_SORT_CHOICES,
            'search_suggestions': search_suggestions,
            'recommendations': recommendations,
            'q': q,
            'city': city,
            'state': state,
            'store_id': store_id,
            'category': category,
            'selected_unit': unit_type,
            'min_price': request.GET.get('min_price', '').strip(),
            'max_price': request.GET.get('max_price', '').strip(),
            'max_moq': request.GET.get('max_moq', '').strip(),
            'in_stock_only': in_stock_only,
            'sort': sort,
            'has_active_filters': has_active_filters,
        },
    )


@retailer_required
def add_to_cart_view(request, product_id):
    if request.method != 'POST':
        return redirect('retailer_catalog')

    next_target = safe_redirect_url(request, request.POST.get('next', ''), fallback='')

    with transaction.atomic():
        product = get_object_or_404(Stock.objects.select_for_update(), pk=product_id)
        try:
            qty = int(request.POST.get('quantity') or product.min_order_quantity)
        except ValueError:
            qty = product.min_order_quantity

        if qty < product.min_order_quantity:
            messages.error(request, f'Minimum order quantity for {product.product_name} is {product.min_order_quantity}.')
            return redirect(next_target or 'retailer_catalog')

        if qty > product.available_stock_count:
            messages.error(request, f'Only {product.available_stock_count} units available for {product.product_name}.')
            return redirect(next_target or 'retailer_catalog')

        cart, _ = Cart.objects.get_or_create(retailer=request.user)
        item, created = CartItem.objects.select_for_update().get_or_create(
            cart=cart,
            product=product,
            defaults={'quantity': qty},
        )
        if not created:
            new_qty = item.quantity + qty
            if new_qty > product.available_stock_count:
                messages.error(request, f'Cannot exceed available stock ({product.available_stock_count}).')
                return redirect(next_target or 'retailer_cart')
            item.quantity = new_qty
            item.save(update_fields=['quantity'])

    messages.success(request, f'Added {qty} x {product.product_name} to cart.')
    return redirect(next_target or 'retailer_cart')


@retailer_required
def retailer_cart_view(request):
    cart, _ = Cart.objects.get_or_create(retailer=request.user)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'update_item':
            with transaction.atomic():
                item = get_object_or_404(
                    CartItem.objects.select_for_update().select_related('product'),
                    pk=request.POST.get('item_id'),
                    cart=cart,
                )
                try:
                    qty = int(request.POST.get('quantity') or 0)
                except ValueError:
                    qty = 0
                if qty <= 0:
                    item.delete()
                    messages.info(request, f'Removed {item.product.product_name} from cart.')
                elif qty < item.product.min_order_quantity:
                    messages.error(request, f'Minimum order quantity is {item.product.min_order_quantity}.')
                elif qty > item.product.available_stock_count:
                    messages.error(request, f'Only {item.product.available_stock_count} units in stock.')
                else:
                    item.quantity = qty
                    item.save(update_fields=['quantity'])
                    messages.success(request, 'Cart updated.')
            return redirect('retailer_cart')

        if action == 'remove_item':
            item = get_object_or_404(CartItem, pk=request.POST.get('item_id'), cart=cart)
            item.delete()
            return redirect('retailer_cart')

        if action == 'clear_cart':
            cart.items.all().delete()
            messages.info(request, 'Cart cleared.')
            return redirect('retailer_cart')

        if action == 'checkout':
            use_credit = request.POST.get('payment_choice') == 'credit'
            store_ids = cart.items.values_list('product__store_id', flat=True).distinct()
            transport_modes_by_store = {
                sid: request.POST.get(f'transport_mode_{sid}', '').strip()
                for sid in store_ids
                if request.POST.get(f'transport_mode_{sid}', '').strip()
            }
            try:
                orders = create_orders_from_cart(
                    retailer=request.user,
                    delivery_address=request.POST.get('delivery_address', request.user.shipping_address).strip(),
                    delivery_city=request.POST.get('delivery_city', request.user.city).strip(),
                    delivery_state=request.POST.get('delivery_state', request.user.state).strip(),
                    delivery_pincode=request.POST.get('delivery_pincode', request.user.pin_code).strip(),
                    contact_phone=request.POST.get('contact_phone', request.user.phone_number).strip(),
                    notes=request.POST.get('notes', '').strip(),
                    use_credit=use_credit,
                    transport_modes_by_store=transport_modes_by_store,
                )
                msg = (
                    f'Placed {len(orders)} order(s) on credit (balance allowed down to -₹{request.user.credit_limit})!'
                    if use_credit
                    else f'Placed {len(orders)} order(s) successfully!'
                )
                messages.success(request, msg)
                if len(orders) == 1:
                    return redirect('retailer_order_detail', order_id=orders[0].order_id)
                return redirect('retailer_orders')
            except BusinessRuleError as exc:
                messages.error(request, str(exc))
                return redirect('retailer_cart')

    items = list(cart.items.select_related('product', 'product__store'))
    grouped_map = {}
    for ci in items:
        store = ci.product.store
        if store.id not in grouped_map:
            options, rate_map, default_mode, default_fee, default_days = _build_store_transport_options(
                store, request.user.city or '', request.user.state or ''
            )
            grouped_map[store.id] = {
                'store': store,
                'items': [],
                'subtotal': Decimal('0.00'),
                'gst_total': Decimal('0.00'),
                'delivery_fee': default_fee,
                'estimated_days': default_days,
                'selected_transport_mode': default_mode,
                'transport_options': options,
                'rates_json': json.dumps(rate_map),
            }
        entry = grouped_map[store.id]
        base_line = (ci.product.price * ci.quantity).quantize(Decimal('0.01'))
        taxed_unit = (ci.product.price * (Decimal('1.00') + ci.product.gst_rate / Decimal('100.00'))).quantize(Decimal('0.01'))
        taxed_line = (taxed_unit * ci.quantity).quantize(Decimal('0.01'))
        gst_line = (taxed_line - base_line).quantize(Decimal('0.01'))
        entry['items'].append({
            'obj': ci,
            'base_line': base_line,
            'gst_line': gst_line,
            'taxed_line': taxed_line,
        })
        entry['subtotal'] += base_line
        entry['gst_total'] += gst_line

    store_groups = list(grouped_map.values())
    total_subtotal = Decimal('0.00')
    total_gst = Decimal('0.00')
    total_delivery = Decimal('0.00')
    for g in store_groups:
        g['grand_total'] = g['subtotal'] + g['gst_total'] + g['delivery_fee']
        total_subtotal += g['subtotal']
        total_gst += g['gst_total']
        total_delivery += g['delivery_fee']

    cart_summary = {
        'items_count': sum(ci.quantity for ci in items),
        'line_count': len(items),
        'store_count': len(store_groups),
        'subtotal': total_subtotal,
        'gst_total': total_gst,
        'delivery_total': total_delivery,
        'grand_total': total_subtotal + total_gst + total_delivery,
    }
    return render(
        request,
        'retailer/cart.html',
        {
            'cart': cart,
            'items': items,
            'store_groups': store_groups,
            'cart_summary': cart_summary,
        },
    )


@retailer_required
def retailer_orders_view(request):
    base_orders = (
        Order.objects.filter(customer=request.user)
        .select_related('store', 'shipment')
        .prefetch_related('items__product')
    )
    q = request.GET.get('q', '').strip()
    queue = request.GET.get('queue', '').strip()
    status_filter = request.GET.get('status', '').strip()
    payment_filter = request.GET.get('payment_status', '').strip()
    min_total = parse_decimal_param(request.GET.get('min_total'))
    max_total = parse_decimal_param(request.GET.get('max_total'))
    sort = request.GET.get('sort', '').strip()

    orders, queue_tabs = filter_and_sort_orders(
        base_orders,
        role='RETAILER',
        queue=queue,
        q=q,
        status=status_filter,
        payment_status=payment_filter,
        min_total=min_total,
        max_total=max_total,
        sort=sort,
    )

    return render(
        request,
        'retailer/orders.html',
        {
            'orders': orders,
            'queue_tabs': queue_tabs,
            'queue': queue,
            'q': q,
            'status_choices': Order.OrderStatus.choices,
            'payment_choices': Order.PaymentStatus.choices,
            'sort_choices': ORDER_SORT_CHOICES,
            'status_filter': status_filter,
            'payment_filter': payment_filter,
            'min_total': request.GET.get('min_total', '').strip(),
            'max_total': request.GET.get('max_total', '').strip(),
            'sort': sort,
            'has_active_filters': any([q, queue, status_filter, payment_filter, min_total is not None, max_total is not None, sort]),
        },
    )


@retailer_required
def retailer_order_detail_view(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related('store', 'customer', 'shipment').prefetch_related(
            'items__product', 'status_logs__changed_by', 'payments'
        ),
        order_id=order_id,
        customer=request.user,
    )

    if request.method == 'POST':
        action = request.POST.get('action')
        if order.status in (Order.OrderStatus.COMPLETED, Order.OrderStatus.CANCELLED):
            if action == 'reorder':
                pass
            elif action in ('submit_payment', 'use_credit') and order.can_manage_payments:
                pass
            else:
                messages.error(request, 'Completed and cancelled orders are read-only.')
                return redirect('retailer_order_detail', order_id=order.order_id)
        if action == 'cancel_order':
            if order.status != Order.OrderStatus.PENDING:
                messages.error(request, 'Only pending orders can be cancelled.')
            else:
                try:
                    update_order_status(
                        order=order,
                        new_status=Order.OrderStatus.CANCELLED,
                        user=request.user,
                        remarks='Cancelled by retailer',
                    )
                    messages.info(request, 'Order cancelled and stock restored.')
                except BusinessRuleError as exc:
                    messages.error(request, str(exc))
            return redirect('retailer_order_detail', order_id=order.order_id)

        if action == 'reorder':
            cart, _ = Cart.objects.get_or_create(retailer=request.user)
            added = 0
            for item in order.items.select_related('product'):
                if item.product.available_stock_count >= item.quantity:
                    ci, created = CartItem.objects.get_or_create(
                        cart=cart, product=item.product, defaults={'quantity': item.quantity}
                    )
                    if not created:
                        ci.quantity = min(ci.quantity + item.quantity, item.product.available_stock_count)
                        ci.save(update_fields=['quantity'])
                    added += 1
            messages.success(request, f'Added {added} item(s) from order {order.short_id} to your cart.')
            return redirect('retailer_cart')

        if action == 'confirm_delivery':
            try:
                confirm_order_delivery(
                    order=order,
                    retailer=request.user,
                    remarks=request.POST.get('remarks', '').strip(),
                )
                messages.success(request, f'Delivery confirmed! Order #{order.short_id} is now Completed.')
            except BusinessRuleError as exc:
                messages.error(request, str(exc))
            return redirect('retailer_order_detail', order_id=order.order_id)

        if action == 'use_credit':
            try:
                apply_credit_to_order(order=order, retailer=request.user)
                messages.success(request, f'Order #{order.short_id} added to your credit ledger (allowed down to -₹{request.user.credit_limit}).')
            except BusinessRuleError as exc:
                messages.error(request, str(exc))
            return redirect('retailer_order_detail', order_id=order.order_id)

        if action == 'submit_payment':
            payment_method = request.POST.get('payment_method', Paymentdetails.PaymentMethod.UPI)
            if payment_method == Paymentdetails.PaymentMethod.CREDIT:
                try:
                    apply_credit_to_order(order=order, retailer=request.user)
                    messages.success(request, f'Order #{order.short_id} added to your credit ledger (allowed down to -₹{request.user.credit_limit}).')
                except BusinessRuleError as exc:
                    messages.error(request, str(exc))
                return redirect('retailer_order_detail', order_id=order.order_id)

            try:
                amount = Decimal(request.POST.get('amount') or '0')
                proof_file = (
                    request.FILES.get('proof_file')
                    if payment_method == Paymentdetails.PaymentMethod.UPI
                    else None
                )
                record_payment(
                    order=order,
                    retailer=request.user,
                    amount=amount,
                    payment_method=payment_method,
                    reference_number=request.POST.get('reference_number', '').strip(),
                    proof_file=proof_file,
                    notes=request.POST.get('notes', '').strip(),
                    recorded_by=request.user,
                    auto_verify=False,
                )
                messages.success(request, 'Payment submitted for wholesaler verification.')
            except Exception as exc:
                messages.error(request, str(exc))
            return redirect('retailer_order_detail', order_id=order.order_id)

    return render(
        request,
        'retailer/order_detail.html',
        {
            'order': order,
            'payment_methods': [
                (val, label) for val, label in Paymentdetails.PaymentMethod.choices
                if val != Paymentdetails.PaymentMethod.CREDIT
            ],
        },
    )


@retailer_required
def retailer_payments_view(request):
    payments = Paymentdetails.objects.filter(retailer=request.user).select_related('order', 'order__store')
    orders = Order.objects.filter(customer=request.user).exclude(status=Order.OrderStatus.CANCELLED).select_related('store')
    totals = _aggregate_order_totals(orders)
    total_billed = totals['total_billed']
    total_paid = totals['total_paid']
    total_due = totals['total_due']
    return render(
        request,
        'retailer/payments.html',
        {
            'payments': payments,
            'orders': orders,
            'total_billed': total_billed,
            'total_paid': total_paid,
            'total_due': total_due,
        },
    )


@jwt_login_required
def notifications_view(request):
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'mark_all_read':
            Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
            messages.success(request, 'All notifications marked as read.')
        elif action == 'mark_read':
            notif = get_object_or_404(Notification, pk=request.POST.get('notification_id'), recipient=request.user)
            notif.is_read = True
            notif.save(update_fields=['is_read'])
        return redirect('notifications_page')

    notifications = Notification.objects.filter(recipient=request.user).select_related('store', 'product')
    return render(request, 'notifications/list.html', {'notifications': notifications})


@jwt_login_required
def order_invoice_view(request, order_id):
    order = get_object_or_404(
        Order.objects.select_related('store', 'store__owner', 'customer', 'shipment').prefetch_related('items__product'),
        order_id=order_id,
    )
    if order.customer != request.user and order.store.owner != request.user:
        messages.error(request, 'You are not authorized to view this invoice.')
        return redirect('home')
    if order.customer == request.user and order.store.owner != request.user and not order.is_invoice_available_to_buyer:
        messages.warning(
            request,
            'Your invoice will become available to view and download once the order is shipped.',
        )
        return redirect('retailer_order_detail', order_id=order.order_id)
    return render(request, 'orders/invoice.html', {'order': order})
