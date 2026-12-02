import calendar
import json
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.contrib.staticfiles import finders
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Sum, Count, Q, F
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse
from django.templatetags.static import static
from django.views.decorators.http import require_http_methods, require_POST
from django.utils import timezone

from .models import Client, ClientLog, ClientPayment, SubscriptionPlan, Category, Product, StockBatch, Sale, SaleItem, Purchase, UserProfile, CreditRecord, CreditItem, CreditPayment
from .forms import (
    LoginForm, UserCreationForm, UserEditForm,
    CategoryForm, ProductForm, PurchaseForm, SaleForm
)

logger = logging.getLogger(__name__)

MAX_CART_QUANTITY = 100_000
MAX_CUSTOMER_NAME = 200
MAX_INT32 = 2_147_483_647
VALID_PAYMENT_TYPES = {'cash', 'gcash', 'other', 'credit'}
REPORT_TYPES = {'daily', 'monthly', 'inventory', 'credit', 'velocity'}
TELLER_ALLOWED_VIEWS = {'dashboard', 'pos', 'products', 'logout', 'process_sale', 'credit_list', 'credit_add_payment'}


# Tenant helper
def get_client(request):
    if hasattr(request, 'client') and request.client:
        return request.client
    return None


def _role(user):
    """'owner', 'teller', or None. A user with no profile has no role."""
    profile = getattr(user, 'profile', None)
    return profile.role if profile else None


# Decorator for owner-only views
def owner_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if _role(request.user) != 'owner':
            messages.error(request, "You don't have permission to access this page.")
            return redirect('dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


# Decorator for teller-restricted views. Anyone who is not an owner (including
# users with no profile) is limited to TELLER_ALLOWED_VIEWS.
def teller_can_view(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if _role(request.user) != 'owner' and view_func.__name__ not in TELLER_ALLOWED_VIEWS:
            messages.error(request, "You don't have permission to access this page.")
            return redirect('dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


def _parse_iso_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _is_plain_int(value):
    return isinstance(value, str) and value.isascii() and value.isdigit()


# ==================== PWA ====================

def pwa_manifest(request):
    """Served from static/manifest.json (same file the static checks read)."""
    path = finders.find('manifest.json')
    if not path:
        raise Http404('Manifest not found')
    manifest = json.loads(Path(path).read_text(encoding='utf-8'))
    return JsonResponse(manifest, content_type='application/manifest+json')


def service_worker(request):
    """Served from the site root so its scope covers the whole app."""
    path = finders.find('sw.js')
    if not path:
        raise Http404('Service worker not found')
    response = HttpResponse(Path(path).read_bytes(), content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response


def offline(request):
    return render(request, 'offline.html')


# ==================== AUTH VIEWS ====================

def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username']
            password = form.cleaned_data['password']
            user = authenticate(request, username=username, password=password)
            if user is not None:
                # Check subscription
                if hasattr(user, 'profile') and user.profile.client:
                    client = user.profile.client
                    if not client.is_active:
                        messages.error(request, 'Your account has been deactivated. Contact support.')
                        return render(request, 'login.html', {'form': LoginForm()})
                    if not client.is_subscription_valid and not user.is_superuser:
                        messages.error(request, 'Your subscription has expired. Contact support to renew.')
                        return render(request, 'login.html', {'form': LoginForm()})
                    # Show warning 3 days before trial or payment expiry
                    if not user.is_superuser:
                        if client.subscription_status == 'trial' and client.trial_end_date:
                            days_left = (client.trial_end_date - timezone.localdate()).days
                            if 0 < days_left <= 3:
                                messages.warning(request, f'Your trial ends in {days_left} day{"s" if days_left > 1 else ""}. Please contact support to renew.')
                        elif client.subscription_status != 'active' and client.paid_until_date:
                            days_left = (client.paid_until_date - timezone.localdate()).days
                            if 0 < days_left <= 3:
                                messages.warning(request, f'Your subscription ends in {days_left} day{"s" if days_left > 1 else ""}. Please contact support to renew.')
                login(request, user)
                return redirect('dashboard')
            else:
                messages.error(request, 'Invalid username or password.')
    else:
        form = LoginForm()
    return render(request, 'login.html', {'form': form})


@require_http_methods(["GET", "POST"])
def register(request):
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        store_name = request.POST.get('store_name', '').strip()
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        errors = []
        if not store_name: errors.append('Store name is required.')
        if not username: errors.append('Username is required.')
        if len(username) < 3: errors.append('Username must be at least 3 characters.')
        if len(password) < 6: errors.append('Password must be at least 6 characters.')
        if password != confirm_password: errors.append('Passwords do not match.')
        if User.objects.filter(username=username).exists(): errors.append('Username already taken.')

        if errors:
            for e in errors:
                messages.error(request, e)
            return render(request, 'register.html', {
                'store_name': store_name, 'username': username,
            })

        client = Client.objects.create(
            name=store_name,
            subdomain=username.lower().replace(' ', '-'),
            subscription_status='free',
            monthly_rate=299,
        )

        user = User.objects.create_user(username=username, password=password)
        UserProfile.objects.create(user=user, client=client, role='owner')

        user = authenticate(request, username=username, password=password)
        if user:
            login(request, user)
            messages.success(request, f'Welcome {store_name}! Your store is on the Free plan forever.')
            return redirect('dashboard')

        messages.error(request, 'Registration failed. Please try again.')
        return redirect('login')

    return render(request, 'register.html', {
        'store_name': '', 'username': '',
    })


def logout_view(request):
    logout(request)
    return redirect('login')


# ==================== DASHBOARD ====================

@login_required
@teller_can_view
def dashboard(request):
    client = get_client(request)
    today = timezone.localdate()

    # Today's sales
    today_sales = Sale.objects.filter(client=client, sale_date__date=today)
    total_sales = today_sales.aggregate(total=Sum('total_amount'))['total'] or 0
    transaction_count = today_sales.count()

    # Today's credit payments received
    today_credit_payments = CreditPayment.objects.filter(client=client, payment_date__date=today)
    today_credit_received = today_credit_payments.aggregate(total=Sum('amount'))['total'] or 0

    # Total outstanding credit (all unpaid/partial)
    total_outstanding = CreditRecord.objects.filter(
        client=client, status__in=['unpaid', 'partial']
    ).aggregate(total=Sum('remaining_balance'))['total'] or 0

    # Low stock items
    low_stock_products = []
    for product in Product.objects.filter(client=client, is_active=True):
        if product.is_low_stock:
            low_stock_products.append({
                'name': product.name,
                'current_stock': product.current_stock,
                'reorder_level': product.reorder_level
            })

    # Near expiry items
    near_expiry_items = []
    warning_date = today + timedelta(days=7)
    for batch in StockBatch.objects.filter(
        client=client,
        remaining_quantity__gt=0,
        expiry_date__lte=warning_date,
        expiry_date__gte=today,
        product__track_expiry=True
    ).select_related('product'):
        days_left = (batch.expiry_date - today).days
        near_expiry_items.append({
            'product': batch.product.name,
            'expiry_date': batch.expiry_date.strftime('%b %d, %Y'),
            'days_left': days_left
        })

    # Client expiry notifications (for superuser)
    expiring_clients = []
    expired_clients = []
    if request.user.is_superuser:
        today = timezone.localdate()
        for c in Client.objects.filter(is_active=True):
            if c.status_display == 'expired':
                expired_clients.append(c)
            elif c.status_display == 'expiring':
                expiring_clients.append(c)

    context = {
        'total_sales': total_sales,
        'transaction_count': transaction_count,
        'low_stock_count': len(low_stock_products),
        'near_expiry_count': len(near_expiry_items),
        'low_stock_products': low_stock_products[:5],
        'near_expiry_items': near_expiry_items[:5],
        'total_outstanding': total_outstanding,
        'today_credit_received': today_credit_received,
        'expiring_clients': expiring_clients,
        'expired_clients': expired_clients,
    }
    return render(request, 'dashboard.html', context)


# ==================== PRODUCTS ====================

@login_required
@teller_can_view
def products(request):
    client = get_client(request)
    search = request.GET.get('search', '')
    category_filter = request.GET.get('category', '')
    stock_filter = request.GET.get('stock', '')
    status_filter = request.GET.get('status', 'active')

    # Filter by active status
    if status_filter == 'inactive':
        products_qs = Product.objects.filter(client=client, is_active=False).select_related('category')
    else:
        products_qs = Product.objects.filter(client=client, is_active=True).select_related('category')

    if search:
        products_qs = products_qs.filter(Q(name__icontains=search) | Q(sku__icontains=search))

    # Ignore a non-numeric or out-of-range category instead of a 500
    # (SQLite raises OverflowError for integers beyond 64 bits).
    if category_filter and _is_plain_int(category_filter) and int(category_filter) <= MAX_INT32:
        products_qs = products_qs.filter(category_id=int(category_filter))

    # Stock filters convert to list (can't paginate queryset after)
    if stock_filter == 'low':
        products = [p for p in products_qs if p.is_low_stock]
        page_obj = None
    elif stock_filter == 'out':
        products = [p for p in products_qs if p.current_stock == 0]
        page_obj = None
    else:
        paginator = Paginator(products_qs, 30)
        page_number = request.GET.get('page', 1)
        page_obj = paginator.get_page(page_number)
        products = page_obj

    categories = Category.objects.filter(client=client, is_active=True)

    context = {
        'products': products,
        'categories': categories,
        'search': search,
        'category_filter': category_filter,
        'stock_filter': stock_filter,
        'status_filter': status_filter,
        'page_obj': page_obj,
        'product_count': client.active_product_count,
        'product_limit': client.product_limit,
        'is_premium': client.is_premium,
    }
    return render(request, 'products.html', context)


@login_required
@owner_required
def add_product(request):
    client = get_client(request)
    if request.method == 'POST':
        form = ProductForm(request.POST, client=client)
        if form.is_valid():
            if not client.is_premium and not request.user.is_superuser:
                limit = client.product_limit
                if client.active_product_count >= limit:
                    messages.error(
                        request,
                        f'Free plan is limited to {limit} active products. '
                        'Upgrade to Premium for unlimited products.'
                    )
                    categories = Category.objects.filter(client=client, is_active=True)
                    return render(request, 'product_form.html', {
                        'form': form, 'categories': categories, 'title': 'Add Product'
                    })
            product = form.save(commit=False)
            product.client = client
            product.save()
            messages.success(request, 'Product added successfully!')
            return redirect('products')
    else:
        form = ProductForm(client=client)

    categories = Category.objects.filter(client=client, is_active=True)
    return render(request, 'product_form.html', {'form': form, 'categories': categories, 'title': 'Add Product'})


@login_required
@owner_required
def edit_product(request, pk):
    client = get_client(request)
    product = get_object_or_404(Product, pk=pk, client=client)

    if request.method == 'POST':
        form = ProductForm(request.POST, instance=product, client=client)
        if form.is_valid():
            form.save()
            messages.success(request, 'Product updated successfully!')
            return redirect('products')
    else:
        form = ProductForm(instance=product, client=client)

    categories = Category.objects.filter(client=client, is_active=True)
    stock_batches = product.stock_batches.all().order_by('purchase_date')

    return render(request, 'product_form.html', {
        'form': form,
        'categories': categories,
        'product': product,
        'stock_batches': stock_batches,
        'title': 'Edit Product'
    })


@login_required
@owner_required
@require_POST
def archive_product(request, pk):
    client = get_client(request)
    product = get_object_or_404(Product, pk=pk, client=client)
    product.is_active = False
    product.save()
    messages.success(request, f'{product.name} has been archived.')
    return redirect('products')


@login_required
@owner_required
@require_POST
def unarchive_product(request, pk):
    client = get_client(request)
    product = get_object_or_404(Product, pk=pk, client=client)
    product.is_active = True
    product.save()
    messages.success(request, f'{product.name} has been restored.')
    return redirect('products')


# ==================== CATEGORIES ====================

@login_required
@owner_required
def categories(request):
    client = get_client(request)
    categories = Category.objects.filter(client=client)
    return render(request, 'categories.html', {'categories': categories})


@login_required
@owner_required
def add_category(request):
    client = get_client(request)
    if request.method == 'POST':
        form = CategoryForm(request.POST)
        if form.is_valid():
            category = form.save(commit=False)
            category.client = client
            category.save()
            messages.success(request, 'Category added successfully!')
            return redirect('categories')
    else:
        form = CategoryForm()
    return render(request, 'category_form.html', {'form': form, 'title': 'Add Category'})


@login_required
@owner_required
def edit_category(request, pk):
    client = get_client(request)
    category = get_object_or_404(Category, pk=pk, client=client)
    if request.method == 'POST':
        form = CategoryForm(request.POST, instance=category)
        if form.is_valid():
            form.save()
            messages.success(request, 'Category updated successfully!')
            return redirect('categories')
    else:
        form = CategoryForm(instance=category)
    return render(request, 'category_form.html', {'form': form, 'title': 'Edit Category'})


# ==================== POS / SALES ====================

@login_required
@teller_can_view
def pos(request):
    client = get_client(request)
    search = request.GET.get('search', '')
    category_id = request.GET.get('category', '')

    products = Product.objects.filter(client=client, is_active=True).select_related('category')
    categories = Category.objects.filter(client=client, is_active=True)

    if search:
        products = products.filter(Q(name__icontains=search) | Q(sku__icontains=search))
    # Ignore non-numeric or out-of-range ids instead of a 500 (SQLite overflows past 64 bits).
    if not (_is_plain_int(category_id) and int(category_id) <= MAX_INT32):
        category_id = ''
    if category_id:
        products = products.filter(category_id=int(category_id))

    paginator = Paginator(products, 25)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    context = {
        'products': page_obj,
        'search': search,
        'category_id': int(category_id) if category_id else '',
        'categories': categories,
        'page_obj': page_obj,
    }
    return render(request, 'pos.html', context)


class CartError(Exception):
    """A problem the teller can fix (bad quantity, not enough stock, ...). Shown as a 400."""


def _sale_error(message, status=400):
    return JsonResponse({'success': False, 'error': message}, status=status)


def _parse_cart(raw_items, client):
    """Validate the cart and return [(product, quantity), ...] with duplicate lines merged.
    Only this client's active products are accepted."""
    if not isinstance(raw_items, list) or not raw_items:
        raise CartError('No items in cart')

    quantities = {}
    for item in raw_items:
        if not isinstance(item, dict):
            raise CartError('Invalid cart item')
        try:
            product_id = int(item.get('product_id'))
            quantity = int(item.get('quantity'))
        except (TypeError, ValueError):
            raise CartError('Each item needs a valid product and quantity')
        if quantity < 1:
            raise CartError('Quantity must be at least 1')
        if quantity > MAX_CART_QUANTITY:
            raise CartError('Quantity is too large')
        quantities[product_id] = quantities.get(product_id, 0) + quantity

    by_id = {p.pk: p for p in Product.objects.filter(
        client=client, pk__in=quantities.keys(), is_active=True)}
    lines = []
    for product_id, quantity in quantities.items():
        product = by_id.get(product_id)
        if product is None:
            raise CartError('An item in the cart is no longer available. Please refresh the page.')
        lines.append((product, quantity))
    return lines


def _allocate_stock(product, quantity, today):
    """Take `quantity` units from the product's usable batches, oldest first (FIFO).
    Expired batches are skipped. Returns the units taken from each batch.
    Must run inside transaction.atomic(); raises CartError (rolling back the sale)
    when there is not enough stock."""
    batches = (product.stock_batches
               .select_for_update()
               .filter(remaining_quantity__gt=0)
               .exclude(expiry_date__lt=today)
               .order_by('purchase_date', 'expiry_date', 'id'))

    needed = quantity
    taken = []
    for batch in batches:
        if needed == 0:
            break
        take = min(batch.remaining_quantity, needed)
        batch.remaining_quantity -= take
        batch.save(update_fields=['remaining_quantity'])
        taken.append(take)
        needed -= take

    if needed > 0:
        available = quantity - needed
        raise CartError(
            f'Not enough stock for {product.name}. Only {available} available, '
            f'but {quantity} requested.'
        )
    return taken


@login_required
@teller_can_view
@require_http_methods(["POST"])
def process_sale(request):
    client = get_client(request)
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, UnicodeDecodeError):
        return _sale_error('Invalid request data.')
    if not isinstance(data, dict):
        return _sale_error('Invalid request data.')

    payment_type = str(data.get('payment_type', 'cash'))
    if payment_type not in VALID_PAYMENT_TYPES:
        return _sale_error('Unknown payment type.')

    customer_name = str(data.get('customer_name') or '').strip()
    if len(customer_name) > MAX_CUSTOMER_NAME:
        return _sale_error(f'Customer name must be {MAX_CUSTOMER_NAME} characters or fewer.')

    today = timezone.localdate()

    try:
        # One transaction: a failure part-way leaves no sale, credit record or stock change.
        with transaction.atomic():
            lines = _parse_cart(data.get('items'), client)
            total = sum((product.selling_price * qty for product, qty in lines), Decimal('0'))

            if payment_type == 'credit':
                if not customer_name:
                    raise CartError('Customer name required for credit')

                existing_credit = (CreditRecord.objects.select_for_update()
                                   .filter(client=client, customer_name__iexact=customer_name,
                                           status__in=['unpaid', 'partial'])
                                   .first())
                if existing_credit:
                    existing_credit.total_amount += total
                    existing_credit.remaining_balance += total
                    existing_credit.save()
                    credit = existing_credit
                    message = f'Added to existing credit for {customer_name}. Total owed: ₱{existing_credit.remaining_balance}'
                else:
                    credit = CreditRecord.objects.create(
                        client=client,
                        customer_name=customer_name,
                        total_amount=total,
                        remaining_balance=total,
                        status='unpaid',
                        created_by=request.user
                    )
                    message = f'Credit / Utang recorded for {customer_name}!'

                for product, quantity in lines:
                    CreditItem.objects.create(
                        client=client,
                        credit_record=credit,
                        product=product,
                        quantity=quantity,
                        unit_price=product.selling_price,
                        subtotal=product.selling_price * quantity,
                    )
                    _allocate_stock(product, quantity, today)

                return JsonResponse({'success': True, 'sale_id': credit.id, 'total': str(total), 'message': message})

            # Regular sale (cash, gcash, other)
            sale = Sale.objects.create(
                client=client,
                total_amount=total,
                payment_type=payment_type,
                created_by=request.user
            )
            for product, quantity in lines:
                for taken in _allocate_stock(product, quantity, today):
                    SaleItem.objects.create(
                        client=client,
                        sale=sale,
                        product=product,
                        quantity=taken,
                        unit_price=product.selling_price,
                        subtotal=product.selling_price * taken,
                    )

        return JsonResponse({'success': True, 'sale_id': sale.id, 'total': str(total)})

    except CartError as e:
        return _sale_error(str(e))
    except Exception:
        logger.exception('process_sale failed for user %s', request.user.pk)
        return _sale_error('Something went wrong while saving the sale. Nothing was recorded.', status=500)


# ==================== PURCHASE / STOCK IN ====================

@login_required
@owner_required
def purchase(request):
    client = get_client(request)
    purchases = Purchase.objects.filter(client=client).select_related('product')[:20]

    if request.method == 'POST':
        form = PurchaseForm(request.POST, client=client)
        if form.is_valid():
            purchase = form.save(commit=False)
            purchase.client = client
            purchase.created_by = request.user
            purchase.save()
            messages.success(request, 'Stock added successfully!')
            return redirect('purchase')
    else:
        form = PurchaseForm(client=client)

    context = {
        'form': form,
        'purchases': purchases,
    }
    return render(request, 'purchase.html', context)


# ==================== REPORTS ====================

@login_required
@owner_required
def reports(request):
    client = get_client(request)
    report_type = request.GET.get('type', 'daily')
    if report_type not in REPORT_TYPES:
        report_type = 'daily'
    date_str = request.GET.get('date', '')
    month_str = request.GET.get('month', '')

    today = timezone.localdate()

    history_days = client.reports_history_days
    min_history_date = today - timedelta(days=history_days - 1) if history_days else None
    history_clamped = False

    if report_type == 'daily':
        selected_date = today
        if date_str:
            parsed = _parse_iso_date(date_str)
            if parsed is None:
                messages.error(request, 'Invalid date. Showing today instead.')
            else:
                selected_date = parsed

        if min_history_date and selected_date < min_history_date:
            selected_date = min_history_date
            history_clamped = True

        sales = Sale.objects.filter(client=client, sale_date__date=selected_date)
        total_sales = sales.aggregate(total=Sum('total_amount'))['total'] or 0

        purchases = Purchase.objects.filter(client=client, purchase_date=selected_date)
        total_purchases = purchases.aggregate(total=Sum(F('quantity') * F('unit_cost')))['total'] or 0

        profit = total_sales - total_purchases

        transactions = sales.order_by('-sale_date')

        expired_value = 0
        for batch in StockBatch.objects.filter(client=client, remaining_quantity__gt=0, expiry_date__lt=today):
            expired_value += batch.remaining_quantity * batch.unit_cost

        context = {
            'report_type': 'daily',
            'selected_date': selected_date,
            'total_sales': total_sales,
            'total_purchases': total_purchases,
            'profit': profit,
            'expired_value': expired_value,
            'transactions': transactions,
        }

    elif report_type == 'monthly':
        start_date = None
        if month_str:
            try:
                year_str, month_part = month_str.split('-', 1)
                start_date = date(int(year_str), int(month_part), 1)
            except (ValueError, TypeError):
                messages.error(request, 'Invalid month. Showing this month instead.')
        if start_date is None:
            start_date = today.replace(day=1)
        end_date = start_date.replace(day=calendar.monthrange(start_date.year, start_date.month)[1])

        if min_history_date and start_date < min_history_date:
            start_date = min_history_date
            history_clamped = True

        sales = Sale.objects.filter(client=client, sale_date__date__range=[start_date, end_date])
        total_sales = sales.aggregate(total=Sum('total_amount'))['total'] or 0

        purchases = Purchase.objects.filter(client=client, purchase_date__range=[start_date, end_date])
        total_purchases = purchases.aggregate(total=Sum(F('quantity') * F('unit_cost')))['total'] or 0

        profit = total_sales - total_purchases

        top_products = SaleItem.objects.filter(
            client=client,
            sale__sale_date__date__range=[start_date, end_date]
        ).values('product__name').annotate(
            total_qty=Sum('quantity'),
            total_sales=Sum('subtotal')
        ).order_by('-total_sales')[:5]

        context = {
            'report_type': 'monthly',
            'start_date': start_date,
            'end_date': end_date,
            'total_sales': total_sales,
            'total_purchases': total_purchases,
            'profit': profit,
            'top_products': top_products,
        }

    elif report_type == 'inventory':
        products = Product.objects.filter(client=client, is_active=True).select_related('category')

        low_stock = [p for p in products if p.is_low_stock]

        near_expiry = []
        warning_date = today + timedelta(days=7)
        for batch in StockBatch.objects.filter(
            client=client,
            remaining_quantity__gt=0,
            expiry_date__lte=warning_date,
            expiry_date__gte=today,
            product__track_expiry=True
        ).select_related('product'):
            near_expiry.append({
                'product': batch.product.name,
                'batch': batch,
                'days_left': (batch.expiry_date - today).days
            })

        context = {
            'report_type': 'inventory',
            'products': products,
            'low_stock': low_stock,
            'near_expiry': near_expiry,
        }
    
    elif report_type == 'credit':
        today = timezone.localdate()
        
        credit_new_today = CreditRecord.objects.filter(client=client, created_at__date=today).aggregate(
            total=Sum('total_amount')
        )['total'] or 0
        
        credit_payments_today = CreditPayment.objects.filter(client=client, payment_date__date=today).aggregate(
            total=Sum('amount')
        )['total'] or 0
        
        credit_outstanding = CreditRecord.objects.filter(
            client=client, status__in=['unpaid', 'partial']
        ).aggregate(total=Sum('remaining_balance'))['total'] or 0
        
        credit_records = []
        for credit in CreditRecord.objects.filter(client=client):
            paid = credit.total_amount - credit.remaining_balance
            credit_records.append({
                'id': credit.id,
                'customer_name': credit.customer_name,
                'created_at': credit.created_at,
                'total_amount': credit.total_amount,
                'remaining_balance': credit.remaining_balance,
                'paid': paid,
                'status': credit.status,
                'get_status_display': credit.get_status_display,
            })
        
        context = {
            'report_type': 'credit',
            'credit_new_today': credit_new_today,
            'credit_payments_today': credit_payments_today,
            'credit_outstanding': credit_outstanding,
            'credit_records': credit_records,
        }

    else:  # 'velocity'
        sale_items = SaleItem.objects.filter(client=client)
        if min_history_date:
            sale_items = sale_items.filter(sale__sale_date__date__gte=min_history_date)
            history_clamped = True

        fast_moving = sale_items.values('product__name').annotate(
            total_qty=Sum('quantity')
        ).order_by('-total_qty')[:20]

        slow_moving = sale_items.values('product__name').annotate(
            total_qty=Sum('quantity')
        ).order_by('total_qty')[:10]

        context = {
            'report_type': 'velocity',
            'fast_moving': fast_moving,
            'slow_moving': slow_moving,
        }

    context['history_days'] = history_days
    context['history_clamped'] = history_clamped

    return render(request, 'reports.html', context)


# ==================== USER MANAGEMENT ====================

@login_required
@owner_required
def users(request):
    client = get_client(request)
    users = User.objects.filter(profile__client=client).select_related('profile')
    return render(request, 'users.html', {
        'users': users,
        'teller_count': client.teller_count,
        'teller_limit': client.teller_limit,
        'is_premium': client.is_premium,
    })


@login_required
@owner_required
def add_user(request):
    client = get_client(request)
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            role = form.cleaned_data['role']
            if role == 'teller' and not client.is_premium and not request.user.is_superuser:
                if client.teller_count >= client.teller_limit:
                    messages.error(
                        request,
                        'Free plan includes 1 teller. Upgrade to Premium for unlimited tellers.'
                    )
                    return render(request, 'user_form.html', {'form': form, 'title': 'Add User'})
            user = form.save()
            profile = user.profile
            profile.client = client
            profile.save()
            messages.success(request, f'User {user.username} created successfully!')
            return redirect('users')
    else:
        form = UserCreationForm()
    return render(request, 'user_form.html', {'form': form, 'title': 'Add User'})


@login_required
@owner_required
def edit_user(request, pk):
    client = get_client(request)
    user = get_object_or_404(User, pk=pk, profile__client=client)

    if request.method == 'POST':
        form = UserEditForm(request.POST, instance=user)
        if form.is_valid():
            role = form.cleaned_data['role']
            if role == 'teller' and not client.is_premium and not request.user.is_superuser:
                existing_tellers = UserProfile.objects.filter(client=client, role='teller').exclude(user=user).count()
                if existing_tellers >= client.teller_limit:
                    messages.error(
                        request,
                        'Free plan includes 1 teller. Upgrade to Premium for unlimited tellers.'
                    )
                    return render(request, 'user_form.html', {'form': form, 'target_user': user, 'title': 'Edit User'})
            if user == request.user and (
                form.cleaned_data['role'] != 'owner' or not form.cleaned_data['is_active']
            ):
                messages.error(request, "You cannot remove your own owner access or deactivate yourself.")
                return render(request, 'user_form.html', {'form': form, 'target_user': user, 'title': 'Edit User'})
            user = form.save()
            # Users created outside this form (e.g. Django admin) may have no profile yet.
            UserProfile.objects.update_or_create(
                user=user, defaults={'role': form.cleaned_data['role'], 'client': client}
            )
            messages.success(request, 'User updated successfully!')
            return redirect('users')
    else:
        form = UserEditForm(instance=user)

    # Named target_user (not "user") so the navbar keeps showing the logged-in user.
    return render(request, 'user_form.html', {'form': form, 'target_user': user, 'title': 'Edit User'})


@login_required
@owner_required
@require_POST
def deactivate_user(request, pk):
    client = get_client(request)
    user = get_object_or_404(User, pk=pk, profile__client=client)
    if user == request.user:
        messages.error(request, "You cannot deactivate yourself.")
    else:
        user.is_active = False
        user.save()
        messages.success(request, f'User {user.username} has been deactivated.')
    return redirect('users')


@login_required
@owner_required
@require_POST
def activate_user(request, pk):
    client = get_client(request)
    user = get_object_or_404(User, pk=pk, profile__client=client)
    user.is_active = True
    user.save()
    messages.success(request, f'User {user.username} has been activated.')
    return redirect('users')


# ==================== CREDIT / UTANG VIEWS ====================

@login_required
@teller_can_view
@require_http_methods(["GET", "POST"])
def credit_list(request):
    client = get_client(request)
    filter_status = request.GET.get('status', 'all')
    
    # Recalculate balances if needed (POST only: it writes to the database)
    if request.method == 'POST' and request.POST.get('recalculate') == '1':
        for credit in CreditRecord.objects.filter(client=client):
            paid = credit.payments.aggregate(total=Sum('amount'))['total'] or 0
            credit.remaining_balance = credit.total_amount - paid
            if credit.remaining_balance <= 0:
                credit.remaining_balance = 0
                credit.status = 'paid'
            elif paid > 0:
                credit.status = 'partial'
            else:
                credit.status = 'unpaid'
            credit.save()
        messages.success(request, 'Credit balances recalculated.')
        return redirect('credit_list')
    
    credits = CreditRecord.objects.filter(client=client)
    
    if filter_status == 'unpaid':
        credits = credits.filter(status='unpaid')
    elif filter_status == 'partial':
        credits = credits.filter(status='partial')
    elif filter_status == 'paid':
        credits = credits.filter(status='paid')
    
    # Calculate total outstanding
    total_outstanding = CreditRecord.objects.filter(
        client=client, status__in=['unpaid', 'partial']
    ).aggregate(total=Sum('remaining_balance'))['total'] or 0
    
    context = {
        'credits': credits,
        'filter_status': filter_status,
        'total_outstanding': total_outstanding,
    }
    return render(request, 'credit.html', context)


@login_required
@teller_can_view
def credit_add_payment(request, pk):
    client = get_client(request)
    if request.method != 'POST':
        return redirect('credit_list')

    amount_str = request.POST.get('amount', '').strip()
    if not amount_str:
        messages.error(request, 'Please enter an amount.')
        return redirect('credit_list')

    try:
        amount = Decimal(amount_str).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        messages.error(request, 'Invalid amount. Please enter a number.')
        return redirect('credit_list')

    if not amount.is_finite() or amount <= 0:
        messages.error(request, 'Please enter a valid amount.')
        return redirect('credit_list')

    try:
        # Lock the row so two tellers paying at once cannot both pass the balance check.
        with transaction.atomic():
            credit = get_object_or_404(CreditRecord.objects.select_for_update(), pk=pk, client=client)

            if amount > credit.remaining_balance:
                messages.error(request, f'Amount exceeds remaining balance of ₱{credit.remaining_balance}.')
                return redirect('credit_list')

            CreditPayment.objects.create(
                client=client,
                credit_record=credit,
                amount=amount,
                created_by=request.user
            )

            credit.remaining_balance -= amount
            if credit.remaining_balance <= 0:
                credit.remaining_balance = 0
                credit.status = 'paid'
            else:
                credit.status = 'partial'
            credit.save()
            # No Sale row here: the CreditPayment is the record of this money
            # (see test_credit_payment_does_not_create_fake_sale).

        messages.success(request, f'Payment of ₱{amount:.2f} recorded for {credit.customer_name}.')
    except Http404:
        raise
    except Exception:
        logger.exception('credit payment failed for credit %s', pk)
        messages.error(request, 'Something went wrong recording the payment. Nothing was saved.')

    return redirect('credit_list')


@login_required
@owner_required
def credit_delete(request, pk):
    client = get_client(request)
    credit = get_object_or_404(CreditRecord, pk=pk, client=client)
    
    if credit.status != 'paid':
        messages.error(request, 'Only fully paid credit records can be deleted.')
        return redirect('reports')
    
    customer_name = credit.customer_name
    credit.delete()
    messages.success(request, f'Credit record for {customer_name} has been deleted.')
    return redirect('reports')


# ==================== API VIEWS ====================

@login_required
def api_products(request):
    client = get_client(request)
    products = Product.objects.filter(client=client, is_active=True)
    data = [{
        'id': p.id, 'name': p.name, 'sku': p.sku,
        'selling_price': str(p.selling_price), 'current_stock': p.current_stock,
    } for p in products]
    return JsonResponse(data, safe=False)


# ==================== CLIENT MANAGEMENT (Superuser only) ====================

@login_required
def client_list(request):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')
    
    clients = Client.objects.all()
    today = timezone.localdate()
    return render(request, 'clients.html', {
        'clients': clients,
        'today': today,
    })


@login_required
def client_add(request):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')
    
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        subdomain = request.POST.get('subdomain', '').strip()
        trial_days = int(request.POST.get('trial_days', 15))
        subscription_status = request.POST.get('subscription_status', 'trial')
        
        if not name or not subdomain:
            messages.error(request, 'Name and subdomain are required.')
            return redirect('client_list')
        
        if Client.objects.filter(subdomain=subdomain).exists():
            messages.error(request, f'Subdomain "{subdomain}" is already taken.')
            return redirect('client_list')
        
        client = Client.objects.create(
            name=name,
            subdomain=subdomain,
            subscription_status=subscription_status,
            trial_end_date=timezone.localdate() + timedelta(days=trial_days) if subscription_status == 'trial' else None,
            notes=request.POST.get('notes', ''),
        )
        
        ClientLog.objects.create(
            client=client,
            action='Client created',
            details=f'Subscription: {subscription_status}',
            changed_by=request.user,
        )
        
        # Create owner user for the client
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        
        if username and password:
            user = User.objects.create_user(username=username, password=password)
            UserProfile.objects.create(user=user, client=client, role='owner')
        
        messages.success(request, f'Client "{name}" created successfully!')
        return redirect('client_list')
    
    return redirect('client_list')


@login_required
def client_detail(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')
    
    client = get_object_or_404(Client, pk=pk)
    payments = ClientPayment.objects.filter(client=client).select_related('plan', 'recorded_by')
    logs = ClientLog.objects.filter(client=client)[:50]
    owner_profile = client.profiles.filter(role='owner').first()
    plans = SubscriptionPlan.objects.filter(is_active=True)
    
    # Compute next due date and amount
    today = timezone.localdate()
    next_due_date = client.paid_until_date if client.paid_until_date and client.paid_until_date >= today else today
    amount_due = client.monthly_rate
    
    return render(request, 'client_detail.html', {
        'c': client,
        'payments': payments,
        'logs': logs,
        'owner_username': owner_profile.user.username if owner_profile else '',
        'today': today,
        'plans': plans,
        'next_due_date': next_due_date,
        'amount_due': amount_due,
    })


@login_required
def client_edit(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')
    
    client = get_object_or_404(Client, pk=pk)
    
    if request.method == 'POST':
        old_status = client.subscription_status
        old_rate = client.monthly_rate
        
        client.name = request.POST.get('name', client.name)
        client.subdomain = request.POST.get('subdomain', client.subdomain)
        client.subscription_status = request.POST.get('subscription_status', client.subscription_status)
        client.is_active = request.POST.get('is_active') == 'on'
        client.monthly_rate = request.POST.get('monthly_rate', client.monthly_rate)
        trial_days = int(request.POST.get('trial_days', 15))
        
        paid_until = request.POST.get('paid_until', '').strip()
        if paid_until:
            client.paid_until_date = paid_until
        
        if client.subscription_status == 'trial':
            client.trial_end_date = timezone.localdate() + timedelta(days=trial_days)
        elif client.subscription_status == 'active':
            client.trial_end_date = None
        else:
            client.trial_end_date = client.trial_end_date
        
        client.notes = request.POST.get('notes', client.notes)
        
        # Build change log details
        changes = []
        if old_status != client.subscription_status:
            changes.append(f'Status: {old_status} → {client.subscription_status}')
        
        client.save()
        
        if changes:
            ClientLog.objects.create(
                client=client,
                action='Client updated',
                details='; '.join(changes),
                changed_by=request.user,
            )
        
        # Update owner username/password if provided
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        
        if username and password:
            owner_profile = client.profiles.filter(role='owner').first()
            if owner_profile:
                owner_profile.user.username = username
                owner_profile.user.set_password(password)
                owner_profile.user.save()
        
        messages.success(request, f'Client "{client.name}" updated successfully!')
        return redirect('client_list')
    
    owner_profile = client.profiles.filter(role='owner').first()
    return render(request, 'client_edit.html', {
        'c': client,
        'owner_username': owner_profile.user.username if owner_profile else ''
    })


@login_required
def record_payment(request, pk):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')
    
    client = get_object_or_404(Client, pk=pk)
    
    if request.method == 'POST':
        amount = request.POST.get('amount')
        payment_method = request.POST.get('payment_method')
        reference = request.POST.get('reference', '')
        paid_until = request.POST.get('paid_until')
        plan_id = request.POST.get('plan_id', '')
        notes = request.POST.get('notes', '')
        
        # Auto-compute paid_until if plan selected and no manual date
        plan = None
        if plan_id and plan_id.isdigit():
            plan = get_object_or_404(SubscriptionPlan, pk=plan_id)
            if not paid_until:
                paid_until = (timezone.localdate() + timedelta(days=plan.duration_days)).isoformat()
        
        if not amount or not paid_until:
            messages.error(request, 'Amount and Paid Until date are required.')
            return redirect('client_detail', pk=client.pk)

        payment = ClientPayment.objects.create(
            client=client,
            plan=plan,
            amount=amount,
            payment_method=payment_method,
            reference=reference,
            paid_until=paid_until,
            notes=notes,
            recorded_by=request.user,
        )

        if client.paid_until_date is None or payment.paid_until > client.paid_until_date:
            client.paid_until_date = payment.paid_until

        if client.subscription_status not in ('active', 'locked'):
            client.subscription_status = 'expired'

        client.save()

        ClientLog.objects.create(
            client=client,
            action=f'Payment recorded: ₱{amount} via {payment_method}',
            details=f'Covered until {paid_until}. Ref: {reference}',
            changed_by=request.user,
        )

        messages.success(request, f'Payment of ₱{amount} recorded for {client.name}!')
        return redirect('client_detail', pk=client.pk)

    return redirect('client_detail', pk=client.pk)


@login_required
def my_subscription(request):
    client = get_client(request)
    today = timezone.localdate()
    payments = ClientPayment.objects.filter(client=client).select_related('plan', 'recorded_by')
    next_due_date = client.paid_until_date if client.paid_until_date and client.paid_until_date >= today else today
    amount_due = client.monthly_rate
    
    return render(request, 'my_subscription.html', {
        'c': client,
        'payments': payments,
        'today': today,
        'next_due_date': next_due_date,
        'amount_due': amount_due,
        'is_premium': client.is_premium,
        'product_count': client.active_product_count,
        'product_limit': client.product_limit,
        'teller_count': client.teller_count,
        'teller_limit': client.teller_limit,
        'reports_history_days': client.reports_history_days,
    })


@login_required
def checkout(request, plan_id):
    client = get_client(request)
    plan = get_object_or_404(SubscriptionPlan, pk=plan_id, is_active=True)

    from .paymongo import create_checkout_session
    base_url = request.build_absolute_uri('/')[:-1]
    success_url = base_url + reverse('checkout_success', args=[plan_id])
    cancel_url = base_url + reverse('my_subscription')

    checkout_url, session_id = create_checkout_session(client, plan, success_url, cancel_url)
    if checkout_url:
        return redirect(checkout_url)

    messages.error(request, 'Unable to process payment right now. Please try again later or contact support.')
    return redirect('my_subscription')


@login_required
def checkout_success(request, plan_id):
    plan = get_object_or_404(SubscriptionPlan, pk=plan_id, is_active=True)
    client = get_client(request)
    today = timezone.localdate()

    paid_until = max(client.paid_until_date, today) if client.paid_until_date else today
    paid_until += timedelta(days=plan.duration_days)

    ClientPayment.objects.create(
        client=client,
        plan=plan,
        amount=plan.price,
        payment_method='gcash',
        reference=f'Auto-{plan.name}-{timezone.now().strftime("%Y%m%d%H%M%S")}',
        paid_until=paid_until,
        notes=f'Online payment via PayMongo - {plan.name}',
        recorded_by=request.user,
    )

    client.paid_until_date = paid_until
    client.subscription_status = 'active'
    client.save()

    ClientLog.objects.create(
        client=client,
        action=f'Auto-payment: ₱{plan.price} via PayMongo',
        details=f'{plan.name} - covered until {paid_until}',
        changed_by=request.user,
    )

    messages.success(request, f'Payment successful! Your subscription is active until {paid_until}.')
    return redirect('my_subscription')


from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
def paymongo_webhook(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        payload = request.body.decode('utf-8')
        signature = request.META.get('HTTP_PAYMONGO_SIGNATURE', '')

        from .paymongo import verify_webhook_signature
        if not verify_webhook_signature(payload, signature):
            return JsonResponse({'error': 'Invalid signature'}, status=401)

        data = json.loads(payload)
        event = data.get('data', {}).get('attributes', {}).get('type', '')

        if event == 'checkout_session.payment.paid':
            attrs = data['data']['attributes']['data']['attributes']
            session_id = data['data']['attributes']['data']['id']
            payment_status = attrs.get('status', '')
            payment_intent = attrs.get('payments', [{}])[0].get('id', '') if attrs.get('payments') else ''

            if payment_status != 'paid':
                return JsonResponse({'status': 'ignored', 'payment_status': payment_status})

            # Parse client_id and plan_id from description/line items
            line_items = attrs.get('line_items', []) or attrs.get('description', '').split()
            desc_text = ' '.join(
                (item.get('description') if isinstance(item, dict) else str(item))
                for item in line_items
            )
            import re
            client_match = re.search(r'client#(\d+)', desc_text)
            plan_match = re.search(r'plan#(\d+)', desc_text)
            client_id = client_match.group(1) if client_match else None
            plan_id = plan_match.group(1) if plan_match else None

            if client_id and plan_id:
                from store.models import Client, SubscriptionPlan, ClientPayment, ClientLog
                from django.utils import timezone
                from datetime import timedelta

                client = Client.objects.filter(pk=client_id).first()
                plan = SubscriptionPlan.objects.filter(pk=plan_id, is_active=True).first()

                if client and plan:
                    today = timezone.localdate()
                    paid_until = max(client.paid_until_date, today) if client.paid_until_date else today
                    paid_until += timedelta(days=plan.duration_days)

                    ClientPayment.objects.create(
                        client=client,
                        plan=plan,
                        amount=plan.price,
                        payment_method='gcash',
                        reference=f'PayMongo-{session_id[:12]}',
                        paid_until=paid_until,
                        notes=f'Online payment via PayMongo (session {session_id})',
                        recorded_by=None,
                    )

                    client.paid_until_date = paid_until
                    client.subscription_status = 'active'
                    client.save()

                    ClientLog.objects.create(
                        client=client,
                        action=f'Auto-payment: &#x20B1;{plan.price} via PayMongo',
                        details=f'{plan.name} - covered until {paid_until}',
                        changed_by=None,
                    )

        return JsonResponse({'status': 'ok'})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@login_required
def admin_dashboard(request):
    if not request.user.is_superuser:
        messages.error(request, "Access denied.")
        return redirect('dashboard')

    today = timezone.localdate()
    clients = Client.objects.all()

    total = clients.count()
    active = sum(1 for c in clients if c.status_display == 'active')
    expiring = sum(1 for c in clients if c.status_display == 'expiring')
    expired_count = sum(1 for c in clients if c.status_display == 'expired')

    recent_payments = ClientPayment.objects.select_related('client', 'recorded_by')[:20]
    recent_logs = ClientLog.objects.select_related('client', 'changed_by')[:20]

    monthly_revenue = sum(p.amount for p in ClientPayment.objects.filter(created_at__month=today.month, created_at__year=today.year))

    return render(request, 'admin_dashboard.html', {
        'total_clients': total,
        'active_clients': active,
        'expiring_clients': expiring,
        'expired_clients': expired_count,
        'clients': clients,
        'recent_payments': recent_payments,
        'recent_logs': recent_logs,
        'monthly_revenue': monthly_revenue,
        'today': today,
    })