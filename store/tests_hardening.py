import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from .models import (
    Client as StoreClient, Category, Product, StockBatch, Sale, SaleItem, Purchase,
    UserProfile, CreditRecord, CreditPayment,
)


def make_user(username, role, store):
    user = User.objects.create_user(username=username, password=f'pw-{username}-123')
    UserProfile.objects.create(user=user, role=role, client=store)
    return user


class StoreTestCase(TestCase):
    """Shared fixtures: one owner, one teller, one product with 10 units in stock."""

    def setUp(self):
        self.store = StoreClient.objects.create(name='Store A', subdomain='store-a', subscription_status='active')
        self.owner = make_user('owner', 'owner', self.store)
        self.teller = make_user('teller', 'teller', self.store)
        self.category = Category.objects.create(client=self.store, name='Drinks')
        self.product = Product.objects.create(
           client=self.store, name='Coke 350ml', sku='COKE-350', category=self.category,
            selling_price=Decimal('20.00'), cost_price=Decimal('15.00'), reorder_level=3,
        )
        self.batch = StockBatch.objects.create(
           client=self.store, product=self.product, quantity=10, remaining_quantity=10,
            unit_cost=Decimal('15.00'), purchase_date=timezone.localdate(),
        )
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        self.teller_client = Client()
        self.teller_client.force_login(self.teller)
        self.anon = Client()

    def post_sale(self, client, items, payment_type='cash', customer_name=''):
        return client.post(
            reverse('process_sale'),
            data=json.dumps({'items': items, 'payment_type': payment_type,
                             'customer_name': customer_name}),
            content_type='application/json',
        )


# ==================== PAGE / URL SWEEP (no 500s) ====================

class UrlSweepTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.credit = CreditRecord.objects.create(
            client=self.store, customer_name='Aling Nena', total_amount=Decimal('50'),
            remaining_balance=Decimal('50'), status='unpaid', created_by=self.owner,
        )
        Sale.objects.create(client=self.store, total_amount=Decimal('20'), payment_type='cash', created_by=self.owner)

    def static_urls(self):
        return [
            reverse('dashboard'), reverse('products'), reverse('add_product'),
            reverse('categories'), reverse('add_category'), reverse('pos'),
            reverse('purchase'), reverse('reports'), reverse('users'),
            reverse('add_user'), reverse('credit_list'), reverse('api_products'),
            reverse('login'),
        ]

    def dynamic_urls(self):
        return [
            reverse('edit_product', args=[self.product.pk]),
            reverse('archive_product', args=[self.product.pk]),
            reverse('unarchive_product', args=[self.product.pk]),
            reverse('edit_category', args=[self.category.pk]),
            reverse('edit_user', args=[self.teller.pk]),
            reverse('deactivate_user', args=[self.teller.pk]),
            reverse('activate_user', args=[self.teller.pk]),
            reverse('credit_add_payment', args=[self.credit.pk]),
            reverse('credit_delete', args=[self.credit.pk]),
        ]

    def test_owner_pages_never_500(self):
        for url in self.static_urls() + self.dynamic_urls():
            with self.subTest(url=url):
                # get() raises on unhandled exceptions, which is what a 500 is.
                if url in self.post_only_urls():
                    response = self.owner_client.post(url)
                else:
                    response = self.owner_client.get(url)
                self.assertIn(response.status_code, (200, 302), url)

    def post_only_urls(self):
        return {
            reverse('archive_product', args=[self.product.pk]),
            reverse('unarchive_product', args=[self.product.pk]),
            reverse('deactivate_user', args=[self.teller.pk]),
            reverse('activate_user', args=[self.teller.pk]),
        }

    def test_state_changes_reject_get(self):
        # A GET must never change data (prevents link-based / prefetch-triggered changes).
        self.product.refresh_from_db()
        was_active = self.product.is_active
        for url in self.post_only_urls():
            with self.subTest(url=url):
                self.assertEqual(self.owner_client.get(url).status_code, 405)
        self.product.refresh_from_db()
        self.assertEqual(self.product.is_active, was_active)

    def test_teller_pages_never_500(self):
        for url in self.static_urls() + self.dynamic_urls():
            with self.subTest(url=url):
                response = self.teller_client.get(url)
                self.assertIn(response.status_code, (200, 302), url)

    def test_anonymous_protected_pages_redirect_to_login(self):
        protected = [u for u in self.static_urls() if u not in (reverse('login'),)]
        for url in protected:
            with self.subTest(url=url):
                response = self.anon.get(url)
                self.assertEqual(response.status_code, 302, url)
                self.assertIn(reverse('login'), response['Location'])

    def test_garbage_query_strings_never_500(self):
        bad_queries = [
            'type=bogus', 'type=daily&date=2026-99-99', 'type=daily&date=notadate',
            'type=monthly&month=abc', 'type=monthly&month=2026-13', 'type=monthly&month=2026',
            'search=%00%ff', 'category=abc', 'category=99999999999999999999', 'stock=low', 'stock=out', 'status=inactive',
            'status=weird', 'status=all', 'status=partial', 'status=paid', 'recalculate=1',
            'type=velocity', 'type=inventory', 'type=credit', 'type=monthly',
        ]
        pages = [reverse('products'), reverse('reports'), reverse('credit_list'), reverse('pos')]
        for page in pages:
            for query in bad_queries:
                for client in (self.owner_client, self.teller_client):
                    with self.subTest(page=page, query=query):
                        response = client.get(f'{page}?{query}')
                        self.assertIn(response.status_code, (200, 302))

    def test_unknown_url_returns_404_not_500(self):
        response = self.owner_client.get('/this/does/not/exist/')
        self.assertEqual(response.status_code, 404)

    def test_api_products_returns_stock(self):
        response = self.owner_client.get(reverse('api_products'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['name'], 'Coke 350ml')
        self.assertEqual(data[0]['current_stock'], 10)

    def test_post_only_endpoint_rejects_get(self):
        response = self.owner_client.get(reverse('process_sale'))
        self.assertEqual(response.status_code, 405)


# ==================== ROLE PERMISSIONS ====================

class PermissionTests(StoreTestCase):
    def test_teller_cannot_reach_owner_pages(self):
        for name in ['add_product', 'add_category', 'categories', 'purchase', 'reports', 'users', 'add_user']:
            with self.subTest(name=name):
                response = self.teller_client.get(reverse(name))
                self.assertEqual(response.status_code, 302)

    def test_teller_can_use_pos_and_credit(self):
        self.assertEqual(self.teller_client.get(reverse('pos')).status_code, 200)
        self.assertEqual(self.teller_client.get(reverse('credit_list')).status_code, 200)

    def test_user_without_profile_is_treated_as_teller(self):
        bare = User.objects.create_user('bare', password='pw-bare-123')
        client = Client()
        client.force_login(bare)
        # No profile must not grant owner pages.
        self.assertEqual(client.get(reverse('reports')).status_code, 302)
        self.assertEqual(client.get(reverse('purchase')).status_code, 302)

    def test_add_user_creates_profile(self):
        self.owner_client.post(reverse('add_user'), {
            'username': 'newteller', 'first_name': '', 'last_name': '', 'email': '',
            'password': 'pw-new-123', 'role': 'teller',
        })
        new = User.objects.get(username='newteller')
        self.assertEqual(new.profile.role, 'teller')

    def test_edit_user_without_store_profile_is_not_reachable(self):
        # Users outside any store (no profile/client) must not be editable by a store owner.
        bare = User.objects.create_user('legacy', password='pw-legacy-123')
        response = self.owner_client.post(reverse('edit_user', args=[bare.pk]), {
            'username': 'legacy', 'first_name': '', 'last_name': '', 'email': '',
            'is_active': 'on', 'password': '', 'role': 'owner',
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(UserProfile.objects.filter(user=bare).exists())

    def test_add_user_page_does_not_show_change_password(self):
        response = self.owner_client.get(reverse('add_user'))
        self.assertNotContains(response, 'Change Password')
        self.assertContains(response, 'Set Password')

    def test_edit_user_page_navbar_shows_logged_in_user(self):
        # The page must not overwrite the template's "user" (the logged-in user drives the navbar).
        response = self.owner_client.get(reverse('edit_user', args=[self.teller.pk]))
        self.assertEqual(response.context['user'].username, 'owner')
        self.assertEqual(response.context['target_user'].username, 'teller')

    def test_deactivate_self_is_blocked(self):
        self.owner_client.post(reverse('deactivate_user', args=[self.owner.pk]))
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active)


# ==================== POS / SALES ====================

class ProcessSaleTests(StoreTestCase):
    def test_cash_sale_deducts_stock_and_records_sale(self):
        response = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 3}])
        data = response.json()
        self.assertTrue(data['success'], data)
        self.assertEqual(Decimal(data['total']), Decimal('60.00'))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.remaining_quantity, 7)
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(SaleItem.objects.first().quantity, 3)

    def test_sale_spanning_two_batches_fifo(self):
        StockBatch.objects.create(
            client=self.store, product=self.product, quantity=5, remaining_quantity=5,
            unit_cost=Decimal('16'), purchase_date=timezone.localdate() + timedelta(days=1),
        )
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 12}]).json()
        self.assertTrue(data['success'], data)
        self.assertEqual(SaleItem.objects.aggregate(q=Sum('quantity'))['q'], 12)
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 3)

    def test_sale_exceeding_stock_is_rejected_and_nothing_written(self):
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 11}]).json()
        self.assertFalse(data['success'])
        self.assertIn('stock', data['error'].lower())
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.remaining_quantity, 10)
        self.assertEqual(Sale.objects.count(), 0)

    def test_expired_stock_cannot_be_sold(self):
        self.batch.expiry_date = timezone.localdate() - timedelta(days=1)
        self.batch.save()
        self.product.track_expiry = True
        self.product.save()
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 1}]).json()
        self.assertFalse(data['success'])
        self.assertEqual(Sale.objects.count(), 0)

    def test_zero_and_negative_quantities_rejected(self):
        for qty in (0, -5):
            with self.subTest(qty=qty):
                data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': qty}]).json()
                self.assertFalse(data['success'])
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.remaining_quantity, 10)
        self.assertEqual(Sale.objects.count(), 0)

    def test_non_numeric_quantity_rejected_without_500(self):
        response = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 'abc'}])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])

    def test_huge_quantity_rejected(self):
        response = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 10**30}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Sale.objects.count(), 0)

    def test_unknown_product_rejected_and_atomic(self):
        data = self.post_sale(self.teller_client, [
            {'product_id': self.product.pk, 'quantity': 1},
            {'product_id': 999999, 'quantity': 1},
        ]).json()
        self.assertFalse(data['success'])
        # Partial failure must roll back: no sale, no stock deducted.
        self.assertEqual(Sale.objects.count(), 0)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.remaining_quantity, 10)

    def test_empty_cart_rejected(self):
        data = self.post_sale(self.teller_client, []).json()
        self.assertFalse(data['success'])

    def test_malformed_json_rejected_without_500(self):
        response = self.teller_client.post(reverse('process_sale'), data='{bad json',
                                           content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['success'])

    def test_credit_sale_requires_customer_name(self):
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 1}],
                              payment_type='credit', customer_name='  ').json()
        self.assertFalse(data['success'])

    def test_credit_sale_creates_record_and_deducts_stock(self):
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 2}],
                              payment_type='credit', customer_name='Mang Jose').json()
        self.assertTrue(data['success'], data)
        record = CreditRecord.objects.get(customer_name='Mang Jose')
        self.assertEqual(record.remaining_balance, Decimal('40.00'))
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.remaining_quantity, 8)

    def test_credit_sale_adds_to_existing_open_balance(self):
        self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 1}],
                       payment_type='credit', customer_name='Mang Jose')
        self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 1}],
                       payment_type='credit', customer_name='mang jose')
        self.assertEqual(CreditRecord.objects.count(), 1)
        self.assertEqual(CreditRecord.objects.get().remaining_balance, Decimal('40.00'))

    def test_credit_sale_over_stock_rejected(self):
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 50}],
                              payment_type='credit', customer_name='X').json()
        self.assertFalse(data['success'])
        self.assertEqual(CreditRecord.objects.count(), 0)

    def test_process_sale_requires_login(self):
        response = self.post_sale(self.anon, [{'product_id': self.product.pk, 'quantity': 1}])
        self.assertEqual(response.status_code, 302)


class CreditPaymentTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.credit = CreditRecord.objects.create(
            client=self.store, customer_name='Aling Nena', total_amount=Decimal('50'),
            remaining_balance=Decimal('50'), status='unpaid', created_by=self.owner,
        )

    def pay(self, amount, client=None):
        return (client or self.teller_client).post(
            reverse('credit_add_payment', args=[self.credit.pk]), {'amount': amount}, follow=True)

    def test_partial_then_full_payment(self):
        self.pay('20')
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_balance, Decimal('30'))
        self.assertEqual(self.credit.status, 'partial')
        self.pay('30')
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_balance, 0)
        self.assertEqual(self.credit.status, 'paid')
        self.assertEqual(CreditPayment.objects.count(), 2)

    def test_overpayment_rejected(self):
        self.pay('60')
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_balance, Decimal('50'))
        self.assertEqual(CreditPayment.objects.count(), 0)

    def test_invalid_amounts_rejected_without_500(self):
        for amount in ['', '0', '-5', 'abc', 'NaN', 'Infinity', '1e999']:
            with self.subTest(amount=amount):
                response = self.pay(amount)
                self.assertEqual(response.status_code, 200)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_balance, Decimal('50'))
        self.assertEqual(CreditPayment.objects.count(), 0)

    def test_payment_is_recorded_once_without_fake_sale(self):
        # The CreditPayment is the record; no extra Sale row (matches the remote suite).
        self.pay('10')
        self.assertEqual(CreditPayment.objects.count(), 1)
        self.assertFalse(Sale.objects.filter(payment_type='credit_payment').exists())

    def test_credit_delete_only_when_paid(self):
        self.owner_client.get(reverse('credit_delete', args=[self.credit.pk]))
        self.assertTrue(CreditRecord.objects.filter(pk=self.credit.pk).exists())
        self.credit.status = 'paid'
        self.credit.remaining_balance = 0
        self.credit.save()
        self.owner_client.get(reverse('credit_delete', args=[self.credit.pk]))
        self.assertFalse(CreditRecord.objects.filter(pk=self.credit.pk).exists())


# ==================== PURCHASES / PRODUCTS ====================

class PurchaseTests(StoreTestCase):
    def buy(self, qty, cost='10', date=None):
        data = {'product': self.product.pk, 'supplier_name': 'Sup', 'quantity': qty,
                'unit_cost': cost, 'purchase_date': (date or timezone.localdate()).isoformat(),
                'expiry_date': ''}
        return self.owner_client.post(reverse('purchase'), data)

    def test_purchase_adds_stock(self):
        self.buy(5)
        self.assertEqual(self.product.stock_batches.count(), 2)
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 15)

    def test_identical_purchases_are_both_counted(self):
        self.buy(4, cost='15.00')
        self.buy(4, cost='15.00')
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 10 + 4 + 4)

    def test_zero_or_negative_purchase_rejected(self):
        self.buy(0)
        self.buy(-3)
        self.assertEqual(Purchase.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 10)

    def test_negative_price_rejected(self):
        self.buy(2, cost='-1')
        self.assertEqual(Purchase.objects.count(), 0)

    def test_negative_selling_price_rejected(self):
        response = self.owner_client.post(reverse('add_product'), {
            'name': 'Bad', 'sku': 'BAD-1', 'category': self.category.pk,
            'selling_price': '-5', 'cost_price': '1', 'reorder_level': '1',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name='Bad').exists())

    def test_duplicate_sku_rejected(self):
        response = self.owner_client.post(reverse('add_product'), {
            'name': 'Dup', 'sku': 'COKE-350', 'category': self.category.pk,
            'selling_price': '5', 'cost_price': '1', 'reorder_level': '1', 'is_active': 'on',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Product.objects.filter(sku='COKE-350').count(), 1)

    def test_archive_and_restore(self):
        self.owner_client.post(reverse('archive_product', args=[self.product.pk]))
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.owner_client.post(reverse('unarchive_product', args=[self.product.pk]))
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_active)

    def test_inactive_product_not_sellable(self):
        self.product.is_active = False
        self.product.save()
        data = self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 1}]).json()
        # Inactive items should not be sold from the POS either.
        self.assertFalse(data['success'])


# ==================== REPORTS ====================

class ReportTests(StoreTestCase):
    def test_daily_report_totals(self):
        self.post_sale(self.teller_client, [{'product_id': self.product.pk, 'quantity': 2}])
        response = self.owner_client.get(reverse('reports'), {'type': 'daily'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_sales'], Decimal('40.00'))

    def test_daily_report_bad_date_falls_back_to_today(self):
        response = self.owner_client.get(reverse('reports'), {'type': 'daily', 'date': 'nope'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_date'], timezone.localdate())

    def test_monthly_report_bad_month_falls_back(self):
        for month in ['abc', '2026-13', '2026']:
            with self.subTest(month=month):
                response = self.owner_client.get(reverse('reports'), {'type': 'monthly', 'month': month})
                self.assertIn(response.status_code, (200, 302))

    def test_unknown_report_type_falls_back_to_daily(self):
        response = self.owner_client.get(reverse('reports'), {'type': 'bogus'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['report_type'], 'daily')

    def test_monthly_report_range(self):
        response = self.owner_client.get(reverse('reports'), {'type': 'monthly', 'month': '2026-02'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['end_date'].day, 28)

    def test_monthly_report_december_rollover(self):
        response = self.owner_client.get(reverse('reports'), {'type': 'monthly', 'month': '2026-12'})
        self.assertEqual(response.context['end_date'].day, 31)


# ==================== ERROR PAGES ====================

class ErrorPageTests(StoreTestCase):
    def test_custom_404_page_renders(self):
        response = self.anon.get('/no-such-page-xyz/')
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, 'Page not found', status_code=404)


# ==================== PWA ====================

class PwaTests(StoreTestCase):
    def test_manifest_is_valid_installable_json(self):
        response = self.anon.get(reverse('pwa_manifest'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('manifest', response['Content-Type'])
        manifest = json.loads(response.content)
        self.assertEqual(manifest['display'], 'standalone')
        self.assertTrue(manifest['name'])
        self.assertTrue(manifest['short_name'])
        self.assertTrue(manifest['start_url'])
        sizes = {icon['sizes'] for icon in manifest['icons']}
        self.assertIn('192x192', sizes)
        self.assertIn('512x512', sizes)
        self.assertTrue(any('maskable' in icon.get('purpose', '') for icon in manifest['icons']))

    def test_manifest_icons_exist(self):
        from django.conf import settings
        from django.contrib.staticfiles import finders
        manifest = json.loads(self.anon.get(reverse('pwa_manifest')).content)
        for icon in manifest['icons']:
            path = icon['src'].lstrip('/')
            self.assertTrue(path.startswith(settings.STATIC_URL.strip('/')), icon['src'])
            relative = path[len(settings.STATIC_URL.strip('/')) + 1:]
            self.assertIsNotNone(finders.find(relative), f'missing icon {relative}')

    def test_service_worker_served_from_root_scope(self):
        response = self.anon.get(reverse('service_worker'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('javascript', response['Content-Type'])
        self.assertEqual(response['Service-Worker-Allowed'], '/')
        self.assertIn('no-cache', response['Cache-Control'])
        self.assertEqual(reverse('service_worker'), '/sw.js')

    def test_service_worker_never_caches_api_or_post(self):
        body = self.anon.get('/sw.js').content.decode()
        self.assertIn('/api/', body)
        self.assertIn("method !== 'GET'", body.replace('"', "'"))

    def test_offline_page_renders(self):
        response = self.anon.get(reverse('offline'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'offline', status_code=200)

    def test_base_template_links_manifest_and_icons(self):
        response = self.anon.get(reverse('login'))
        self.assertContains(response, 'rel="manifest"')
        self.assertContains(response, 'apple-touch-icon')
        self.assertContains(response, 'theme-color')
        self.assertContains(response, 'serviceWorker')


class RegressionTests(StoreTestCase):
    def test_two_products_without_sku_can_both_be_saved(self):
        # Blank SKUs used to be stored as '' and collide on the unique constraint (500).
        for name in ('No Code A', 'No Code B'):
            response = self.owner_client.post(reverse('add_product'), {
                'name': name, 'sku': '', 'category': self.category.pk,
                'selling_price': '5', 'cost_price': '1', 'reorder_level': '1', 'is_active': 'on',
            })
            self.assertEqual(response.status_code, 302, name)
        self.assertEqual(Product.objects.filter(sku__isnull=True).count(), 2)

    def test_credit_payment_for_missing_record_is_404(self):
        response = self.owner_client.post(reverse('credit_add_payment', args=[999999]), {'amount': '5'})
        self.assertEqual(response.status_code, 404)

    def test_teller_with_no_profile_cannot_use_owner_pages(self):
        bare = User.objects.create_user('nobody', password='pw-nobody-123')
        client = Client()
        client.force_login(bare)
        self.assertEqual(client.get(reverse('users')).status_code, 302)
        self.assertEqual(client.get(reverse('credit_list')).status_code, 200)

    def test_owner_cannot_demote_or_deactivate_self_via_edit(self):
        response = self.owner_client.post(reverse('edit_user', args=[self.owner.pk]), {
            'username': 'owner', 'first_name': '', 'last_name': '', 'email': '',
            'is_active': 'on', 'password': '', 'role': 'teller',
        })
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.profile.role, 'owner')


class SkuScopeTests(TestCase):
    """SKUs must be unique within a store, not across stores."""

    def setUp(self):
        from store.models import Client as StoreClient, Category
        self.a = StoreClient.objects.create(name='Store A', subdomain='sku-a', subscription_status='active')
        self.b = StoreClient.objects.create(name='Store B', subdomain='sku-b', subscription_status='active')
        self.cat_a = Category.objects.create(client=self.a, name='Drinks')
        self.cat_b = Category.objects.create(client=self.b, name='Drinks')

    def test_same_sku_allowed_in_different_stores(self):
        from store.models import Product
        Product.objects.create(client=self.a, name='Coke', sku='SKU-1', category=self.cat_a, selling_price=10)
        Product.objects.create(client=self.b, name='Coke', sku='SKU-1', category=self.cat_b, selling_price=10)
        self.assertEqual(Product.objects.filter(sku='SKU-1').count(), 2)

    def test_duplicate_sku_in_same_store_rejected_by_form(self):
        from store.forms import ProductForm
        from store.models import Product
        Product.objects.create(client=self.a, name='Coke', sku='SKU-2', category=self.cat_a, selling_price=10)
        form = ProductForm({'name': 'Pepsi', 'sku': 'SKU-2', 'category': self.cat_a.pk,
                            'selling_price': '12', 'cost_price': '8', 'reorder_level': '5'}, client=self.a)
        self.assertFalse(form.is_valid())
        self.assertIn('sku', form.errors)

    def test_blank_sku_allowed_for_many_products(self):
        from store.models import Product
        Product.objects.create(client=self.a, name='P1', sku=None, category=self.cat_a, selling_price=10)
        Product.objects.create(client=self.a, name='P2', sku=None, category=self.cat_a, selling_price=10)
        self.assertEqual(Product.objects.filter(client=self.a, sku__isnull=True).count(), 2)
