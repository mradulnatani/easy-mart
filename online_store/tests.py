from datetime import timedelta
from decimal import Decimal
import io
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from .models import (
    Notification,
    Order,
    Paymentdetails,
    ProductAudit,
    ServiceArea,
    Stock,
    StoreDetails,
)
from .qr import generate_qr_matrix, generate_qr_png, generate_qr_svg

User = get_user_model()


class EasyMartEndToEndTests(TestCase):
    def setUp(self):
        self.wholesaler = User.objects.create_user(
            username='wholesaler1',
            email='w1@example.com',
            password='StrongPassword123!',
            role=User.Roles.WHOLESALER,
            business_name='Apex Wholesale Depot',
            phone_number='9876543210',
            shipping_address='12 Industrial Estate',
            city='Ahmedabad',
            state='Gujarat',
            pin_code='380001',
        )
        self.other_wholesaler = User.objects.create_user(
            username='wholesaler2',
            email='w2@example.com',
            password='StrongPassword123!',
            role=User.Roles.WHOLESALER,
            business_name='Metro Supplies',
            phone_number='9876543211',
            shipping_address='44 Market Road',
            city='Mumbai',
            state='Maharashtra',
            pin_code='400001',
        )
        self.retailer = User.objects.create_user(
            username='retailer1',
            email='r1@example.com',
            password='StrongPassword123!',
            role=User.Roles.RETAILER,
            business_name='City Mart Retail',
            phone_number='9123456789',
            shipping_address='88 MG Road',
            city='Pune',
            state='Maharashtra',
            pin_code='411001',
        )
        self.store = StoreDetails.objects.create(
            store_name='Apex Main Hub',
            store_address='12 Industrial Estate',
            city='Ahmedabad',
            state='Gujarat',
            pin_code='380001',
            phone_number='9876543210',
            owner=self.wholesaler,
        )
        self.other_store = StoreDetails.objects.create(
            store_name='Metro Hub',
            store_address='44 Market Road',
            city='Mumbai',
            state='Maharashtra',
            pin_code='400001',
            owner=self.other_wholesaler,
        )
        ServiceArea.objects.create(
            store=self.store,
            state='Maharashtra',
            city='Pune',
            estimated_days=2,
            delivery_fee=Decimal('150.00'),
        )
        self.stock = Stock.objects.create(
            store=self.store,
            sku='SUGAR-50',
            product_name='Refined Sugar',
            category='Groceries',
            price=Decimal('2000.00'),
            gst_rate=Decimal('5.00'),
            capacity='50kg Bag',
            unit_type=Stock.UnitTypes.BAG if hasattr(Stock.UnitTypes, 'BAG') else Stock.UnitTypes.PACK,
            min_order_quantity=2,
            company_name='SweetCo',
            available_stock_count=20,
            low_stock_threshold=5,
        )
        self.other_stock = Stock.objects.create(
            store=self.other_store,
            sku='OIL-15',
            product_name='Sunflower Oil',
            category='Oils',
            price=Decimal('1800.00'),
            capacity='15L Tin',
            company_name='SunCo',
            available_stock_count=15,
        )

    def test_qr_generator_outputs_valid_matrix_svg_and_png(self):
        url = f'http://testserver/store/shop/{self.store.store_id}/'
        matrix = generate_qr_matrix(url)
        size = len(matrix)
        self.assertGreaterEqual(size, 21)
        # Verify top-left 7x7 finder pattern outer ring is dark
        self.assertTrue(all(matrix[0][c] for c in range(7)))
        self.assertTrue(all(matrix[6][c] for c in range(7)))
        self.assertTrue(matrix[3][3])  # center module of finder pattern

        svg = generate_qr_svg(url)
        self.assertIn('<svg ', svg)
        self.assertIn('<path ', svg)

        png = generate_qr_png(url)
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_wholesaler_qr_download_and_scan_redirect_to_products(self):
        # Login via HTML form to obtain JWT cookies
        login_resp = self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        self.assertEqual(login_resp.status_code, 302)
        self.assertIn('access_token', login_resp.cookies)

        qr_page = self.client.get(reverse('wholesaler_store_qr', kwargs={'store_id': self.store.store_id}))
        self.assertEqual(qr_page.status_code, 200)
        self.assertContains(qr_page, self.store.store_name)
        self.assertContains(qr_page, '<svg')

        png_resp = self.client.get(
            reverse('wholesaler_store_qr_download', kwargs={'store_id': self.store.store_id}) + '?format=png'
        )
        self.assertEqual(png_resp.status_code, 200)
        self.assertEqual(png_resp['Content-Type'], 'image/png')
        self.assertTrue(png_resp.content.startswith(b'\x89PNG\r\n\x1a\n'))

        svg_resp = self.client.get(
            reverse('wholesaler_store_qr_download', kwargs={'store_id': self.store.store_id}) + '?format=svg'
        )
        self.assertEqual(svg_resp.status_code, 200)
        self.assertEqual(svg_resp['Content-Type'], 'image/svg+xml')
        self.assertIn(b'<svg ', svg_resp.content)

        # Logout and simulate an anonymous customer/retailer scanning the QR URL
        self.client.get(reverse('logout_page'))
        shop_resp = self.client.get(reverse('shop_products', kwargs={'store_id': self.store.store_id}))
        self.assertEqual(shop_resp.status_code, 200)
        self.assertContains(shop_resp, 'Refined Sugar')
        self.assertNotContains(shop_resp, 'Sunflower Oil')

    def test_cross_role_and_cross_store_permissions(self):
        api = APIClient()
        # Unauthenticated upload denied
        resp = api.post(reverse('enter_stock_details_via_csv'))
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # Retailer cannot edit wholesaler stock
        api.force_authenticate(user=self.retailer)
        resp = api.put(reverse('edit_stock', kwargs={'pk': self.stock.pk}), {'available_stock_count': 99})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Wholesaler2 cannot edit Wholesaler1's stock
        api.force_authenticate(user=self.other_wholesaler)
        resp = api.patch(reverse('edit_stock', kwargs={'pk': self.stock.pk}), {'available_stock_count': 99})
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_csv_upload_and_audit_log(self):
        api = APIClient()
        api.force_authenticate(user=self.wholesaler)

        csv_content = (
            "sku,product_name,category,price,gst_rate,capacity,unit_type,min_order_quantity,company_name,available_stock_count\n"
            "SUGAR-50,Refined Sugar,Groceries,2100.00,5.00,50kg Bag,PACK,2,SweetCo,35\n"
            "TEA-10,Assam Tea,Beverages,1500.00,5.00,10kg Carton,CARTON,1,AssamGold,12\n"
        ).encode('utf-8')
        upload = SimpleUploadedFile('inventory.csv', csv_content, content_type='text/csv')
        resp = api.post(
            reverse('enter_stock_details_via_csv'),
            {'file': upload, 'store_id': str(self.store.store_id)},
            format='multipart',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['created'], 1)
        self.assertEqual(resp.data['updated'], 1)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 35)
        self.assertEqual(ProductAudit.objects.filter(product=self.stock).count(), 1)

    def test_xlsx_excel_upload_api_and_web_view(self):
        # Build a valid .xlsx workbook in memory (sharedStrings + sheet1)
        shared_strings = [
            'sku', 'product_name', 'category', 'price', 'capacity',
            'company_name', 'available_stock_count',
            'SUGAR-50', 'Refined Sugar', 'Groceries', '50kg Bag', 'SweetCo',
            'DAL-30', 'Toor Dal', 'Pulses', '30kg Bag', 'FarmFresh',
        ]
        ss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + ''.join(f'<si><t>{s}</t></si>' for s in shared_strings)
            + '</sst>'
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1">'
            '<c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c>'
            '<c r="E1" t="s"><v>4</v></c><c r="F1" t="s"><v>5</v></c>'
            '<c r="G1" t="s"><v>6</v></c>'
            '</row>'
            '<row r="2">'
            '<c r="A2" t="s"><v>7</v></c><c r="B2" t="s"><v>8</v></c>'
            '<c r="C2" t="s"><v>9</v></c><c r="D2"><v>2200</v></c>'
            '<c r="E2" t="s"><v>10</v></c><c r="F2" t="s"><v>11</v></c>'
            '<c r="G2"><v>50</v></c>'
            '</row>'
            '<row r="3">'
            '<c r="A3" t="s"><v>12</v></c><c r="B3" t="s"><v>13</v></c>'
            '<c r="C3" t="s"><v>14</v></c><c r="D3"><v>3600</v></c>'
            '<c r="E3" t="s"><v>15</v></c><c r="F3" t="s"><v>16</v></c>'
            '<c r="G3"><v>18</v></c>'
            '</row>'
            '</sheetData></worksheet>'
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('xl/sharedStrings.xml', ss_xml)
            zf.writestr('xl/worksheets/sheet1.xml', sheet_xml)
        xlsx_bytes = buf.getvalue()

        # Test via Wholesaler HTML Inventory view
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        upload = SimpleUploadedFile(
            'stock.xlsx',
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        web_resp = self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'upload_spreadsheet',
                'store_id': str(self.store.store_id),
                'file': upload,
            },
        )
        self.assertEqual(web_resp.status_code, 302)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 50)
        self.assertEqual(self.stock.price, Decimal('2200.00'))
        dal = Stock.objects.get(store=self.store, sku='DAL-30')
        self.assertEqual(dal.product_name, 'Toor Dal')
        self.assertEqual(dal.available_stock_count, 18)

    def test_wholesaler_registration_autostore_flexible_csv_and_retailer_visibility(self):
        # Register a new wholesaler via HTML form
        reg_resp = self.client.post(
            reverse('register_page'),
            {
                'role': User.Roles.WHOLESALER,
                'business_name': 'Parag Traders',
                'username': 'parag_w',
                'email': 'parag@example.com',
                'phone_number': '9302956451',
                'shipping_address': '4 Suraj Nagar',
                'city': 'Ujjain',
                'state': 'Madhya Pradesh',
                'pin_code': '456001',
                'password': 'StrongPassword123!',
                'confirm_password': 'StrongPassword123!',
            },
        )
        self.assertEqual(reg_resp.status_code, 302)
        new_wholesaler = User.objects.get(username='parag_w')
        auto_store = StoreDetails.objects.get(owner=new_wholesaler)
        self.assertEqual(auto_store.store_name, 'Parag Traders')

        # Upload CSV with flexible human-friendly headers, currency symbol, and float qty (no target store needed)
        csv_bytes = (
            "Product Name,Category,Rate,Size,Brand,Qty\n"
            "Basmati Rice,Grains,\"₹1,450.00\",25kg Bag,Royal,30.0\n"
        ).encode('utf-8')
        upload = SimpleUploadedFile('products.csv', csv_bytes, content_type='text/csv')
        inv_resp = self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'upload_spreadsheet',
                'file': upload,
            },
            follow=True,
        )
        self.assertEqual(inv_resp.status_code, 200)
        self.assertTrue(Stock.objects.filter(store=auto_store, product_name='Basmati Rice', available_stock_count=30).exists())

        # Retailer logs in and sees the new wholesale store on dashboard & shops page
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        dash_resp = self.client.get(reverse('retailer_dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, 'Parag Traders')

        shops_resp = self.client.get(reverse('retailer_shops'))
        self.assertEqual(shops_resp.status_code, 200)
        self.assertContains(shops_resp, 'Parag Traders')

    def test_upi_only_proof_delivery_confirmation_credit_limit_and_notifications(self):
        # Verify default ₹10,000 credit allowance (-10,000.00 min balance, starts at 0.00)
        self.assertEqual(self.retailer.credit_limit, Decimal('10000.00'))
        self.assertEqual(self.retailer.credit_balance, Decimal('0.00'))
        self.assertEqual(self.retailer.min_credit_balance, Decimal('-10000.00'))
        self.assertEqual(self.retailer.available_credit, Decimal('10000.00'))

        # Create a second retailer who has NOT ordered from self.store
        non_customer = User.objects.create_user(
            username='retailer_other',
            email='rother@example.com',
            password='StrongPassword123!',
            role=User.Roles.RETAILER,
            phone_number='9111222333',
            shipping_address='10 Park St',
        )

        # Retailer places a 4-bag order on credit (4 * 2000 * 1.05 + 150 = 8550.00 <= 10000)
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        self.client.post(
            reverse('add_to_cart', kwargs={'product_id': self.stock.id}),
            {'quantity': 4},
        )
        self.client.post(
            reverse('retailer_cart'),
            {
                'action': 'checkout',
                'delivery_address': '88 MG Road',
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
                'delivery_pincode': '411001',
                'contact_phone': '9123456789',
                'payment_choice': 'credit',
            },
        )
        order = Order.objects.get(customer=self.retailer)
        self.assertTrue(order.is_credit_order)
        self.assertEqual(order.grand_total, Decimal('8550.00'))
        credit_detail = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(credit_detail, 'No payment type or proof of payment is required right now')
        self.assertNotContains(credit_detail, 'Submit Payment Details')
        self.retailer.refresh_from_db()
        self.assertEqual(self.retailer.credit_used, Decimal('8550.00'))
        self.assertEqual(self.retailer.credit_balance, Decimal('-8550.00'))
        self.assertEqual(self.retailer.available_credit, Decimal('1450.00'))

        # Negative balance is displayed in red (-₹8550.00) across retailer dashboard & payments ledger
        self.assertContains(credit_detail, 'class="balance-negative"')
        self.assertContains(credit_detail, '-&#8377;8550.00')
        r_dash = self.client.get(reverse('retailer_dashboard'))
        self.assertContains(r_dash, 'stat-card-debt')
        self.assertContains(r_dash, 'balance-negative')
        self.assertContains(r_dash, '-&#8377;8550.00')
        r_pay = self.client.get(reverse('retailer_payments'))
        self.assertContains(r_pay, '-&#8377;8550.00')
        self.assertContains(r_pay, 'balance-negative')

        # Attempting another credit order exceeding remaining ₹1,450 fails cleanly
        self.client.post(
            reverse('add_to_cart', kwargs={'product_id': self.stock.id}),
            {'quantity': 2},
        )
        over_resp = self.client.post(
            reverse('retailer_cart'),
            {
                'action': 'checkout',
                'delivery_address': '88 MG Road',
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
                'delivery_pincode': '411001',
                'contact_phone': '9123456789',
                'payment_choice': 'credit',
            },
            follow=True,
        )
        self.assertContains(over_resp, 'Credit limit exceeded')
        self.assertEqual(Order.objects.filter(customer=self.retailer).count(), 1)

        # Payment proof is ONLY saved when payment_method is UPI (ignored for CASH)
        non_upi_proof = SimpleUploadedFile('cash.png', b'fakeimg', content_type='image/png')
        self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'submit_payment',
                'amount': '500.00',
                'payment_method': Paymentdetails.PaymentMethod.CASH,
                'proof_file': non_upi_proof,
            },
        )
        cash_payment = Paymentdetails.objects.get(order=order, payment_method=Paymentdetails.PaymentMethod.CASH)
        self.assertFalse(bool(cash_payment.proof_file))

        upi_proof = SimpleUploadedFile('upi.png', b'fakeimg', content_type='image/png')
        self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'submit_payment',
                'amount': '1000.00',
                'payment_method': Paymentdetails.PaymentMethod.UPI,
                'reference_number': 'UPI12345',
                'proof_file': upi_proof,
            },
        )
        upi_payment = Paymentdetails.objects.get(order=order, payment_method=Paymentdetails.PaymentMethod.UPI)
        self.assertTrue(bool(upi_payment.proof_file))

        # Wholesaler marks order DELIVERED (and cannot bypass retailer to mark COMPLETED)
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        bad_complete = self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'update_status', 'status': Order.OrderStatus.COMPLETED},
            follow=True,
        )
        self.assertContains(bad_complete, 'Only the retailer can confirm delivery')

        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'update_status', 'status': Order.OrderStatus.DELIVERED},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.OrderStatus.DELIVERED)
        self.assertFalse(order.retailer_confirmed_delivery)

        # Wholesaler adds a new product -> previous customer (self.retailer) gets notified, non_customer does not
        self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'add_product',
                'store_id': str(self.store.store_id),
                'product_name': 'Organic Jaggery',
                'category': 'Groceries',
                'company_name': 'DesiFarm',
                'capacity': '10kg Box',
                'price': '650.00',
                'available_stock_count': '25',
            },
        )
        self.assertTrue(Notification.objects.filter(recipient=self.retailer, title__icontains='Organic Jaggery').exists())
        self.assertFalse(Notification.objects.filter(recipient=non_customer).exists())

        # Wholesaler restocks an existing product manually & via CSV -> previous customer gets restock alerts
        jaggery = Stock.objects.get(store=self.store, product_name='Organic Jaggery')
        self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'adjust_stock',
                'product_id': str(jaggery.id),
                'new_quantity': '60',
                'reason': ProductAudit.ReasonClass.STOCK_RESTOCK,
            },
        )
        self.assertTrue(
            Notification.objects.filter(recipient=self.retailer, title__icontains='Restocked at').exists()
        )
        self.assertFalse(Notification.objects.filter(recipient=non_customer).exists())

        csv_restock = (
            f"sku,product_name,category,price,capacity,company_name,available_stock_count\n"
            f"{self.stock.sku},Refined Sugar,Groceries,2000.00,50kg Bag,SweetCo,99\n"
        ).encode('utf-8')
        self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'upload_spreadsheet',
                'file': SimpleUploadedFile('restock.csv', csv_restock, content_type='text/csv'),
            },
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.retailer,
                title__icontains='Refined Sugar',
                message__icontains='restocked',
            ).exists()
        )

        # Verify navbar counters & bidirectional notifications for both Wholesaler and Retailer
        self.assertTrue(
            Notification.objects.filter(recipient=self.wholesaler, title__icontains='New order').exists()
        )
        self.assertTrue(
            Notification.objects.filter(recipient=self.wholesaler, title__icontains='Payment confirmation needed').exists()
        )
        w_dash_page = self.client.get(reverse('wholesaler_dashboard'))
        self.assertContains(w_dash_page, 'Recent Action Alerts')
        self.assertContains(w_dash_page, 'nav-badge')

        # Retailer logs in, sees dashboard counters & notifications, confirms delivery (-> COMPLETED)
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        r_dash_page = self.client.get(reverse('retailer_dashboard'))
        self.assertContains(r_dash_page, 'nav-badge')
        notif_page = self.client.get(reverse('notifications_page'))
        self.assertContains(notif_page, 'Organic Jaggery')

        self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'confirm_delivery'},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.OrderStatus.COMPLETED)
        self.assertTrue(order.retailer_confirmed_delivery)
        self.assertIsNotNone(order.retailer_confirmed_at)
        self.assertTrue(
            Notification.objects.filter(recipient=self.wholesaler, title__icontains='Delivery confirmed').exists()
        )

        # Credit-based COMPLETED order with unsettled balance:
        # Retailer still sees "Settle Ledger" and Wholesaler still sees "Manage" (for payments only)
        r_orders = self.client.get(reverse('retailer_orders'))
        self.assertContains(r_orders, '>Settle Ledger<')
        self.assertContains(r_orders, 'status-completed')
        r_detail = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(r_detail, 'Settle Ledger')
        self.assertContains(r_detail, 'status-delivered')
        self.assertContains(r_detail, 'status-pending')

        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        w_orders = self.client.get(reverse('wholesaler_orders'))
        self.assertContains(w_orders, '>Manage<')
        self.assertContains(w_orders, 'status-completed')
        w_detail = self.client.get(reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(w_detail, f'Manage Order #{order.short_id}')
        self.assertNotContains(w_detail, 'Update Status')  # status & logistics stay locked
        self.assertContains(w_detail, 'Record Verified Payment')

        # Attempting to overpay beyond remaining balance is rejected
        overpay_resp = self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'record_payment', 'amount': str(order.balance_due + Decimal('500.00')), 'payment_method': 'CASH'},
            follow=True,
        )
        self.assertContains(overpay_resp, 'exceeds remaining balance due')

        # Wholesaler settles full remaining balance on the credit order -> now becomes strictly read-only ("View")
        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'record_payment', 'amount': str(order.balance_due), 'payment_method': 'CASH'},
        )
        order.refresh_from_db()
        self.assertTrue(order.is_fully_paid)

        w_dash = self.client.get(reverse('wholesaler_dashboard'))
        self.assertContains(w_dash, 'Total Amount Received')
        self.assertContains(w_dash, f'&#8377;{order.grand_total}')
        self.assertContains(w_dash, 'Pending Receivables: <strong>&#8377;0.00</strong>')

        w_orders_settled = self.client.get(reverse('wholesaler_orders'))
        self.assertContains(w_orders_settled, '>View<')
        self.assertNotContains(w_orders_settled, '>Manage<')
        w_detail_settled = self.client.get(reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(w_detail_settled, f'View Order #{order.short_id}')
        self.assertNotContains(w_detail_settled, 'Record Verified Payment')

        blocked_post = self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'record_payment', 'amount': '100.00', 'payment_method': 'CASH'},
            follow=True,
        )
        self.assertContains(blocked_post, 'Completed and cancelled orders are read-only')

        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        r_orders_settled = self.client.get(reverse('retailer_orders'))
        self.assertContains(r_orders_settled, '>View<')
        self.assertNotContains(r_orders_settled, '>Settle Ledger<')
        r_detail_settled = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(r_detail_settled, f'View #{order.short_id}')
        self.assertNotContains(r_detail_settled, 'Settle Ledger')

    def test_retailer_recommendation_algorithm(self):
        # Add another Groceries item from same wholesaler and an unrelated Beverages item
        jaggery = Stock.objects.create(
            store=self.store,
            sku='JAG-10',
            product_name='Desi Jaggery',
            category='Groceries',
            price=Decimal('700.00'),
            capacity='10kg Box',
            company_name='SweetCo',
            available_stock_count=40,
            min_order_quantity=1,
        )
        tea = Stock.objects.create(
            store=self.other_store,
            sku='TEA-5',
            product_name='Green Tea',
            category='Beverages',
            price=Decimal('900.00'),
            capacity='5kg Pack',
            company_name='LeafCo',
            available_stock_count=40,
            min_order_quantity=1,
        )

        # Retailer1 orders self.stock (Groceries / SweetCo / self.store) twice with qty=5
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        for _ in range(2):
            api.post(
                reverse('orders_api'),
                {'items': [{'product_id': self.stock.id, 'quantity': 5}]},
                format='json',
            )

        rec_resp = api.get(reverse('recommendations_api'))
        self.assertEqual(rec_resp.status_code, status.HTTP_200_OK)
        ids = [entry['product']['id'] for entry in rec_resp.data]
        # Repeat-ordered item ranks #1 with suggested_qty=5, and related Groceries/SweetCo item ranks ahead of unrelated Beverages
        self.assertEqual(ids[0], self.stock.id)
        self.assertEqual(rec_resp.data[0]['suggested_qty'], 5)
        self.assertLess(ids.index(jaggery.id), ids.index(tea.id))

        # Dashboard HTML view renders recommendations cleanly
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        dash = self.client.get(reverse('retailer_dashboard'))
        self.assertContains(dash, 'Recommended for Your Shop')
        self.assertContains(dash, 'Desi Jaggery')

    def test_landing_page_for_new_visitors(self):
        # Root URL redirects to /store/ landing page with login & register CTAs
        root = self.client.get('/')
        self.assertEqual(root.status_code, 302)

        # Vercel production host is permitted by ALLOWED_HOSTS
        vercel_root = self.client.get('/', HTTP_HOST='easy-mart-beta.vercel.app')
        self.assertEqual(vercel_root.status_code, 302)

        landing = self.client.get(reverse('home'))
        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, 'Create Free Account')
        self.assertContains(landing, 'Sign In')
        self.assertContains(landing, reverse('login_page'))
        self.assertContains(landing, reverse('register_page'))
        self.assertContains(landing, self.store.store_name)
        self.assertContains(landing, 'Active Retail Buyers')
        self.assertContains(landing, 'easymart_theme_mode')
        self.assertContains(landing, 'id="themeToggleBtn"')
        self.assertContains(landing, 'id="mobileMenuBtn"')
        self.assertContains(landing, 'id="backToTopBtn"')
        self.assertContains(landing, 'hero-centered')
        self.assertContains(landing, 'overview-band')

        # ?role=WHOLESALER pre-selects Wholesaler on the registration page
        reg_w = self.client.get(reverse('register_page') + '?role=WHOLESALER')
        self.assertEqual(reg_w.status_code, 200)
        self.assertContains(reg_w, 'value="WHOLESALER" selected')

    def test_retailer_order_delivery_payment_and_cancellation_flow(self):
        # Retailer logs in via JWT cookies
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )

        # Add 3 bags of Refined Sugar to cart
        add_resp = self.client.post(
            reverse('add_to_cart', kwargs={'product_id': self.stock.id}),
            {'quantity': 3},
        )
        self.assertEqual(add_resp.status_code, 302)

        # Checkout to Pune, Maharashtra (matches ServiceArea fee = 150.00)
        checkout_resp = self.client.post(
            reverse('retailer_cart'),
            {
                'action': 'checkout',
                'delivery_address': '88 MG Road',
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
                'delivery_pincode': '411001',
                'contact_phone': '9123456789',
            },
        )
        self.assertEqual(checkout_resp.status_code, 302)

        order = Order.objects.get(customer=self.retailer)
        self.stock.refresh_from_db()
        # 20 - 3 = 17 remaining
        self.assertEqual(self.stock.available_stock_count, 17)
        # 2000 * 1.05 * 3 = 6300.00 + 150.00 delivery = 6450.00
        self.assertEqual(order.total_price, Decimal('6300.00'))
        self.assertEqual(order.delivery_fee, Decimal('150.00'))
        self.assertEqual(order.grand_total, Decimal('6450.00'))
        self.assertEqual(order.payment_status, Order.PaymentStatus.UNPAID)

        # Retailer submits partial payment proof (3000.00)
        pay_resp = self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'submit_payment',
                'amount': '3000.00',
                'payment_method': Paymentdetails.PaymentMethod.UPI,
                'reference_number': 'UTR99887766',
            },
        )
        self.assertEqual(pay_resp.status_code, 302)
        payment = Paymentdetails.objects.get(order=order)
        self.assertEqual(payment.status, Paymentdetails.VerificationStatus.PENDING)

        # Wholesaler logs in, verifies partial payment, updates shipment & status
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'verify_payment',
                'payment_id': str(payment.payment_id),
                'decision': 'approve',
            },
        )
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal('3000.00'))
        self.assertEqual(order.payment_status, Order.PaymentStatus.PARTIAL)

        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'update_shipment',
                'tracking_number': 'LR-445566',
                'transport_company': 'VRL Logistics',
                'driver_name': 'Ramesh',
                'driver_phone': '9998887776',
                'vehicle_number': 'GJ01AB1234',
                'current_city': 'Surat',
                'current_state': 'Gujarat',
            },
        )
        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'update_status',
                'status': Order.OrderStatus.IN_TRANSIT,
                'location_city': 'Surat',
                'remarks': 'Crossed Surat hub',
            },
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.OrderStatus.IN_TRANSIT)
        self.assertEqual(order.shipment.tracking_number, 'LR-445566')

        # Invoice accessible to wholesaler
        inv_resp = self.client.get(reverse('order_invoice', kwargs={'order_id': order.order_id}))
        self.assertEqual(inv_resp.status_code, 200)
        self.assertContains(inv_resp, 'LR-445566')

        # Cancel test via API restores stock
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        create_resp = api.post(
            reverse('orders_api'),
            {
                'items': [{'product_id': self.stock.id, 'quantity': 2}],
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        new_order_uuid = create_resp.data[0]['order_id']
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 15)

        cancel_resp = api.post(
            reverse('order_status_api', kwargs={'order_id': new_order_uuid}),
            {'status': Order.OrderStatus.CANCELLED},
            format='json',
        )
        self.assertEqual(cancel_resp.status_code, status.HTTP_200_OK)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 17)
        cancelled_order = Order.objects.get(order_id=new_order_uuid)
        self.assertEqual(cancelled_order.balance_due, Decimal('0.00'))

        # Cancelled order shows no outstanding due on retailer views
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        r_cancelled_detail = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': new_order_uuid}))
        self.assertContains(r_cancelled_detail, 'Balance Due: <strong class="balance-settled">&#8377;0.00</strong>')
        self.assertContains(r_cancelled_detail, 'No Due')
        self.assertContains(r_cancelled_detail, 'status-cancelled')

    def test_security_hardening_and_duplicate_stock_merge(self):
        # 1. Open redirect protection ignores external ?next= URLs on login
        login_resp = self.client.post(
            reverse('login_page') + '?next=https://evil.example/phish',
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        self.assertEqual(login_resp.status_code, 302)
        self.assertEqual(login_resp['Location'], reverse('retailer_dashboard'))

        # 2. Unsafe payment proof file extension (.html) is rejected
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        create_resp = api.post(
            reverse('orders_api'),
            {
                'items': [
                    {'product_id': self.stock.id, 'quantity': 2},
                    {'product_id': self.stock.id, 'quantity': 2},
                ],
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        order_pk = create_resp.data[0]['id']
        order_uuid = create_resp.data[0]['order_id']
        # Merged duplicate lines cleanly: 20 - 4 = 16
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 16)

        bad_proof = SimpleUploadedFile('xss.html', b'<script>alert(1)</script>', content_type='text/html')
        pay_resp = self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order_uuid}),
            {
                'action': 'submit_payment',
                'amount': '100.00',
                'payment_method': Paymentdetails.PaymentMethod.UPI,
                'proof_file': bad_proof,
            },
            follow=True,
        )
        self.assertContains(pay_resp, 'Unsupported proof file type')
        self.assertEqual(Paymentdetails.objects.filter(order_id=order_pk).count(), 0)

        # 3. Wholesaler cannot reassign product ownership to another store via editstock
        api.force_authenticate(user=self.wholesaler)
        edit_resp = api.patch(
            reverse('edit_stock', kwargs={'pk': self.stock.pk}),
            {'store': self.other_store.id, 'available_stock_count': 22},
            format='json',
        )
        self.assertEqual(edit_resp.status_code, status.HTTP_200_OK)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.store_id, self.store.id)
        self.assertEqual(self.stock.available_stock_count, 22)

        # 4. XLSX XML DOCTYPE / ENTITY bomb is rejected
        evil_xml = (
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>'
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('xl/worksheets/sheet1.xml', evil_xml)
        evil_xlsx = SimpleUploadedFile(
            'evil.xlsx',
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        upload_resp = api.post(
            reverse('enter_stock_details_via_csv'),
            {'file': evil_xlsx, 'store_id': str(self.store.store_id)},
            format='multipart',
        )
        self.assertEqual(upload_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('DOCTYPE', upload_resp.data['error'])

        # 5. CSV export neutralizes formula-injection prefixes
        Stock.objects.create(
            store=self.store,
            sku='FORM-1',
            product_name='=CMD()',
            category='General',
            price=Decimal('100.00'),
            capacity='1 Unit',
            company_name='+EvilCo',
            available_stock_count=5,
        )
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        export_resp = self.client.get(reverse('wholesaler_inventory_export'))
        self.assertEqual(export_resp.status_code, 200)
        self.assertIn(b"'=CMD()", export_resp.content)
        self.assertIn(b"'+EvilCo", export_resp.content)

    def test_completed_non_credit_order_with_due_shows_settle_ledger_until_paid(self):
        # Retailer places a regular (non-credit) order
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        create_resp = api.post(
            reverse('orders_api'),
            {
                'items': [{'product_id': self.stock.id, 'quantity': 2}],
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(order_id=create_resp.data[0]['order_id'])
        self.assertFalse(order.is_credit_order)

        # Wholesaler marks delivered, retailer confirms delivery -> COMPLETED while balance_due > 0
        api.force_authenticate(user=self.wholesaler)
        api.post(
            reverse('order_status_api', kwargs={'order_id': order.order_id}),
            {'status': Order.OrderStatus.DELIVERED},
            format='json',
        )
        api.force_authenticate(user=self.retailer)
        api.post(
            reverse('order_confirm_delivery_api', kwargs={'order_id': order.order_id}),
            {},
            format='json',
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.OrderStatus.COMPLETED)
        self.assertGreater(order.balance_due, Decimal('0.00'))

        # Customer sees "Settle Ledger" across dashboard, orders, payments, and order detail
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        for view_name in ('retailer_dashboard', 'retailer_orders', 'retailer_payments'):
            resp = self.client.get(reverse(view_name))
            self.assertContains(resp, '>Settle Ledger<')
        detail_resp = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order.order_id}))
        self.assertContains(detail_resp, 'Settle Ledger')

        # Retailer submits full payment on completed order; wholesaler verifies -> becomes View-only
        pay_post = self.client.post(
            reverse('retailer_order_detail', kwargs={'order_id': order.order_id}),
            {
                'action': 'submit_payment',
                'amount': str(order.balance_due),
                'payment_method': Paymentdetails.PaymentMethod.CASH,
            },
            follow=True,
        )
        self.assertContains(pay_post, 'Payment submitted for wholesaler verification')
        payment = Paymentdetails.objects.get(order=order)

        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        w_orders = self.client.get(reverse('wholesaler_orders'))
        self.assertContains(w_orders, '>Manage<')
        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order.order_id}),
            {'action': 'verify_payment', 'payment_id': str(payment.payment_id), 'decision': 'approve'},
        )
        order.refresh_from_db()
        self.assertTrue(order.is_fully_paid)

        w_orders_done = self.client.get(reverse('wholesaler_orders'))
        self.assertContains(w_orders_done, '>View<')
        self.assertNotContains(w_orders_done, '>Manage<')

        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        r_orders_done = self.client.get(reverse('retailer_orders'))
        self.assertContains(r_orders_done, '>View<')
        self.assertNotContains(r_orders_done, '>Settle Ledger<')

    def test_fuzzy_search_price_sort_order_queues_and_auto_filter_ui(self):
        # Create additional stock for price-sort & unit/price-range filtering
        pepper = Stock.objects.create(
            store=self.store,
            sku='PEP-1',
            product_name='Black Peppercorns',
            category='Spices',
            price=Decimal('450.00'),
            gst_rate=Decimal('12.00'),
            capacity='1kg Pack',
            unit_type=Stock.UnitTypes.PACK,
            min_order_quantity=1,
            company_name='SpiceCo',
            available_stock_count=12,
        )

        # Log in as retailer and test typo-tolerant fuzzy catalog search ("Refind Suger" -> "Refined Sugar")
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        fuzzy_resp = self.client.get(reverse('retailer_catalog'), {'q': 'Refind Suger'})
        self.assertEqual(fuzzy_resp.status_code, 200)
        self.assertContains(fuzzy_resp, 'data-auto-filter="true"')
        self.assertContains(fuzzy_resp, 'Showing <strong>1</strong> product(s)')
        fuzzy_grid = fuzzy_resp.content.decode('utf-8').split('<div class="grid grid-3">', 1)[1]
        self.assertIn('Refined Sugar', fuzzy_grid)
        self.assertNotIn('Black Peppercorns', fuzzy_grid)

        # Test price range + price sort order on catalog and API
        price_resp = self.client.get(
            reverse('retailer_catalog'),
            {'min_price': '400', 'max_price': '1900', 'sort': 'price_asc'},
        )
        self.assertEqual(price_resp.status_code, 200)
        price_grid = price_resp.content.decode('utf-8').split('<div class="grid grid-3">', 1)[1]
        self.assertIn('Black Peppercorns', price_grid)
        self.assertIn('Sunflower Oil', price_grid)
        self.assertNotIn('Refined Sugar', price_grid)
        self.assertLess(price_grid.index('Black Peppercorns'), price_grid.index('Sunflower Oil'))

        api = APIClient()
        api_res = api.get(
            reverse('available_stock'),
            {'q': 'Pepprcrn', 'sort': 'price_asc'},
        )
        self.assertEqual(api_res.status_code, status.HTTP_200_OK)
        self.assertEqual(api_res.data[0]['id'], pepper.id)

        # Create orders with different totals & test retailer/wholesaler queues + price sort
        api.force_authenticate(user=self.retailer)
        o1 = api.post(
            reverse('orders_api'),
            {'items': [{'product_id': pepper.id, 'quantity': 1}]},
            format='json',
        ).data[0]
        o2 = api.post(
            reverse('orders_api'),
            {'items': [{'product_id': self.stock.id, 'quantity': 3}]},
            format='json',
        ).data[0]

        r_sorted = self.client.get(reverse('retailer_orders'), {'queue': 'dues', 'sort': 'total_desc'})
        self.assertEqual(r_sorted.status_code, 200)
        self.assertContains(r_sorted, o2['order_id'][:8].upper())
        self.assertContains(r_sorted, 'data-auto-filter="true"')
        content = r_sorted.content.decode('utf-8')
        self.assertLess(content.index(o2['order_id'][:8].upper()), content.index(o1['order_id'][:8].upper()))

        # Wholesaler queue filtering ("pending_approval") and fuzzy search by order prefix
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        w_queue = self.client.get(
            reverse('wholesaler_orders'),
            {'queue': 'pending_approval', 'q': o1['order_id'][:6]},
        )
        self.assertEqual(w_queue.status_code, 200)
        self.assertContains(w_queue, o1['order_id'][:8].upper())
        self.assertContains(w_queue, 'Pending Approval')

    def test_wholesaler_bulk_stock_update_and_filter_preservation(self):
        p2 = Stock.objects.create(
            store=self.store,
            sku='RICE-25',
            product_name='Sona Masoori Rice',
            category='Grains',
            price=Decimal('1350.00'),
            capacity='25kg Bag',
            company_name='GrainCo',
            available_stock_count=10,
        )
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        inv_url = reverse('wholesaler_inventory') + '?q=Rice'
        bulk_resp = self.client.post(
            reverse('wholesaler_inventory'),
            {
                'action': 'bulk_adjust_stock',
                'next': inv_url,
                'product_ids': [str(self.stock.id), str(p2.id)],
                f'qty_{self.stock.id}': '45',
                f'reason_{self.stock.id}': ProductAudit.ReasonClass.STOCK_RESTOCK,
                f'qty_{p2.id}': '28',
                f'reason_{p2.id}': ProductAudit.ReasonClass.STOCK_RESTOCK,
            },
        )
        self.assertEqual(bulk_resp.status_code, 302)
        self.assertEqual(bulk_resp['Location'], inv_url)
        self.stock.refresh_from_db()
        p2.refresh_from_db()
        self.assertEqual(self.stock.available_stock_count, 45)
        self.assertEqual(p2.available_stock_count, 28)
        self.assertTrue(ProductAudit.objects.filter(product=self.stock, new_quantity=45).exists())
        self.assertEqual(ProductAudit.objects.filter(product=self.stock).count(), 1)
        self.assertTrue(ProductAudit.objects.filter(product=p2, new_quantity=28).exists())

    def test_navbar_profile_avatar_menu_and_structured_cart_ui(self):
        # Wholesaler sees top-right profile menu with initial avatar URL & fallback
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        w_dash = self.client.get(reverse('wholesaler_dashboard'))
        self.assertEqual(w_dash.status_code, 200)
        self.assertContains(w_dash, 'id="navProfileMenu"')
        self.assertContains(w_dash, 'ui-avatars.com/api/?name=A')
        self.assertContains(w_dash, 'Profile &amp; Business Details')

        # Retailer sees cart icon button in navbar + grouped store cart summary
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        self.client.post(
            reverse('add_to_cart', kwargs={'product_id': self.stock.id}),
            {'quantity': 2},
        )
        cart_resp = self.client.get(reverse('retailer_cart'))
        self.assertEqual(cart_resp.status_code, 200)
        self.assertContains(cart_resp, 'class="nav-cart-btn active"')
        self.assertEqual(cart_resp.content.decode().count('class="nav-cart-btn'), 1)
        self.assertContains(cart_resp, 'id="navProfileMenu"')
        self.assertContains(cart_resp, 'Estimated GST')
        self.assertContains(cart_resp, 'Estimated Payable Total')
        self.assertContains(cart_resp, self.store.store_name)

    def test_estimated_delivery_date_rejects_past_dates(self):
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        order_uuid = api.post(
            reverse('orders_api'),
            {'items': [{'product_id': self.stock.id, 'quantity': 2}]},
            format='json',
        ).data[0]['order_id']

        past_date = (timezone.localdate() - timedelta(days=2)).isoformat()
        future_date = (timezone.localdate() + timedelta(days=3)).isoformat()

        # API rejects past estimated_delivery_date
        api.force_authenticate(user=self.wholesaler)
        bad_api = api.patch(
            reverse('order_shipment_api', kwargs={'order_id': order_uuid}),
            {'estimated_delivery_date': past_date},
            format='json',
        )
        self.assertEqual(bad_api.status_code, status.HTTP_400_BAD_REQUEST)

        # Web portal rejects past estimated_delivery_date and enforces min=today in HTML
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        detail_page = self.client.get(reverse('wholesaler_order_detail', kwargs={'order_id': order_uuid}))
        self.assertContains(detail_page, f'min="{timezone.localdate().isoformat()}"')

        bad_web = self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order_uuid}),
            {'action': 'update_shipment', 'estimated_delivery_date': past_date},
            follow=True,
        )
        self.assertContains(bad_web, 'Estimated delivery date cannot be in the past.')

        good_web = self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': order_uuid}),
            {'action': 'update_shipment', 'estimated_delivery_date': future_date},
            follow=True,
        )
        self.assertContains(good_web, 'Delivery &amp; shipment details saved.')
        order = Order.objects.get(order_id=order_uuid)
        self.assertEqual(order.shipment.estimated_delivery_date.isoformat(), future_date)

    def test_delivery_pricing_by_transport_vehicle_and_destination(self):
        # Configure multiple transport vehicle rates for self.store:
        # - Pune Truck already exists at ₹150.00 from setUp
        # - Pune Bus Parcel at ₹320.00
        # - Store-wide Train Parcel (no city/state) at ₹450.00 for far-away destinations
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        self.client.post(
            reverse('wholesaler_stores'),
            {
                'action': 'add_service_area',
                'store_id': str(self.store.store_id),
                'transport_mode': ServiceArea.TransportModes.BUS,
                'state': 'Maharashtra',
                'city': 'Pune',
                'estimated_days': '1',
                'delivery_fee': '320.00',
            },
        )
        self.client.post(
            reverse('wholesaler_stores'),
            {
                'action': 'add_service_area',
                'store_id': str(self.store.store_id),
                'transport_mode': ServiceArea.TransportModes.TRAIN,
                'state': '',
                'city': '',
                'estimated_days': '4',
                'delivery_fee': '450.00',
            },
        )
        self.assertTrue(
            ServiceArea.objects.filter(
                store=self.store, city='Pune', transport_mode=ServiceArea.TransportModes.BUS, delivery_fee=Decimal('320.00')
            ).exists()
        )
        self.assertTrue(
            ServiceArea.objects.filter(
                store=self.store, city='', state='', transport_mode=ServiceArea.TransportModes.TRAIN, delivery_fee=Decimal('450.00')
            ).exists()
        )

        # Retailer places an order via cart selecting Bus Parcel for Pune
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        self.client.post(
            reverse('add_to_cart', kwargs={'product_id': self.stock.id}),
            {'quantity': 2},
        )
        cart_resp = self.client.get(reverse('retailer_cart'))
        self.assertContains(cart_resp, 'Bus Parcel / Travels')
        self.assertContains(cart_resp, 'Train / Rail Parcel')

        self.client.post(
            reverse('retailer_cart'),
            {
                'action': 'checkout',
                'delivery_address': 'Shop 9, MG Road',
                'delivery_city': 'Pune',
                'delivery_state': 'Maharashtra',
                'delivery_pincode': '411001',
                'contact_phone': '9000000002',
                f'transport_mode_{self.store.id}': ServiceArea.TransportModes.BUS,
            },
        )
        bus_order = Order.objects.filter(customer=self.retailer).order_by('-created_at').first()
        self.assertEqual(bus_order.delivery_fee, Decimal('320.00'))
        self.assertEqual(bus_order.shipment.transport_mode, ServiceArea.TransportModes.BUS)
        r_detail = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': bus_order.order_id}))
        self.assertContains(r_detail, 'Bus Parcel / Travels')

        # API order for a far-away city (Delhi) via Train falls back to store-wide Train rate (₹450.00)
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        train_resp = api.post(
            reverse('orders_api'),
            {
                'items': [{'product_id': self.stock.id, 'quantity': 2}],
                'delivery_city': 'New Delhi',
                'delivery_state': 'Delhi',
                'transport_mode': ServiceArea.TransportModes.TRAIN,
            },
            format='json',
        )
        self.assertEqual(train_resp.status_code, status.HTTP_201_CREATED)
        train_order = Order.objects.get(order_id=train_resp.data[0]['order_id'])
        self.assertEqual(train_order.delivery_fee, Decimal('450.00'))
        self.assertEqual(train_order.shipment.transport_mode, ServiceArea.TransportModes.TRAIN)

        # Wholesaler switches delivery vehicle on order and recalculates order grand_total & balance_due
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('login_page'),
            {'username': 'wholesaler1', 'password': 'StrongPassword123!'},
        )
        expected_new_total = (bus_order.total_price + Decimal('450.00')).quantize(Decimal('0.01'))
        self.client.post(
            reverse('wholesaler_order_detail', kwargs={'order_id': bus_order.order_id}),
            {
                'action': 'update_shipment',
                'transport_mode': ServiceArea.TransportModes.TRAIN,
                'delivery_fee': '450.00',
            },
            follow=True,
        )
        bus_order.refresh_from_db()
        self.assertEqual(bus_order.shipment.transport_mode, ServiceArea.TransportModes.TRAIN)
        self.assertEqual(bus_order.delivery_fee, Decimal('450.00'))
        self.assertEqual(bus_order.grand_total, expected_new_total)
        self.assertEqual(bus_order.balance_due, expected_new_total)

    def test_multi_category_wholesaler_and_retailer_onboarding_and_filtering(self):
        # 1. Wholesaler registers with a custom trade category (e.g., Solar & Inverters)
        reg_w = self.client.post(
            reverse('register_page'),
            {
                'username': 'solar_wholesaler',
                'email': 'solar@example.com',
                'password': 'StrongPassword123!',
                'confirm_password': 'StrongPassword123!',
                'role': 'WHOLESALER',
                'business_name': 'SunPower Wholesale Depot',
                'business_category': '__custom__',
                'custom_business_category': 'Solar & Inverters',
                'phone_number': '9111222333',
                'shipping_address': 'Plot 12, Industrial Area',
                'city': 'Jaipur',
                'state': 'Rajasthan',
                'pin_code': '302001',
            },
            follow=True,
        )
        self.assertEqual(reg_w.status_code, 200)
        solar_store = StoreDetails.objects.get(owner__username='solar_wholesaler')
        self.assertEqual(solar_store.business_category, 'Solar & Inverters')

        # Wholesaler can also create/update a multi-category hardware + electrical store
        self.client.post(
            reverse('wholesaler_stores'),
            {
                'action': 'update_store_categories',
                'store_id': str(solar_store.store_id),
                'business_category': 'Electrical & Electronics',
                'additional_categories': 'Solar & Inverters, Hardware & Building Materials',
            },
            follow=True,
        )
        solar_store.refresh_from_db()
        self.assertEqual(solar_store.business_category, 'Electrical & Electronics')
        self.assertIn('Hardware & Building Materials', solar_store.all_categories)

        # Wholesaler creates a Plastics store too so multiple distinct verticals exist
        self.client.post(
            reverse('wholesaler_stores'),
            {
                'action': 'create_store',
                'store_name': 'Metro Plastic Depot',
                'business_category': 'Plastic & Polymer Goods',
                'additional_categories': 'Packaging & Paper Products',
                'store_address': '10 Market Yard',
                'city': 'Surat',
                'state': 'Gujarat',
                'pin_code': '395003',
            },
            follow=True,
        )
        plastic_store = StoreDetails.objects.get(store_name='Metro Plastic Depot')
        self.assertEqual(plastic_store.business_category, 'Plastic & Polymer Goods')

        # 2. Retailer joins with a preset trade category (Hardware & Building Materials)
        self.client.get(reverse('logout_page'))
        self.client.post(
            reverse('register_page'),
            {
                'username': 'hw_retailer',
                'email': 'hw@example.com',
                'password': 'StrongPassword123!',
                'confirm_password': 'StrongPassword123!',
                'role': 'RETAILER',
                'business_name': 'Apex Hardware Mart',
                'business_category': 'Hardware & Building Materials',
                'phone_number': '9222333444',
                'shipping_address': 'Shop 5, Station Road',
                'city': 'Jaipur',
                'state': 'Rajasthan',
                'pin_code': '302006',
            },
            follow=True,
        )

        # Retailer filters registered shops by trade category and fuzzy category search
        hw_shops = self.client.get(reverse('retailer_shops'), {'category': 'Hardware & Building Materials'})
        self.assertContains(hw_shops, 'SunPower Wholesale Depot')
        self.assertNotContains(hw_shops, 'Metro Plastic Depot')

        plastic_shops = self.client.get(reverse('retailer_shops'), {'q': 'Plastic'})
        self.assertContains(plastic_shops, 'Metro Plastic Depot')
        self.assertNotContains(plastic_shops, 'SunPower Wholesale Depot')

        # 3. API profile exposes custom business_category and store serializer exposes all_categories
        api = APIClient()
        solar_user = User.objects.get(username='solar_wholesaler')
        api.force_authenticate(user=solar_user)
        profile_resp = api.get(reverse('profile'))
        self.assertEqual(profile_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(profile_resp.data['business_category'], 'Solar & Inverters')
        stores_resp = api.get(reverse('register_store'))
        self.assertEqual(stores_resp.status_code, status.HTTP_200_OK)
        solar_payload = next(item for item in stores_resp.data if item['store_name'] == 'SunPower Wholesale Depot')
        self.assertIn('Electrical & Electronics', solar_payload['all_categories'])

    def test_buyer_invoice_hidden_until_shipped(self):
        api = APIClient()
        api.force_authenticate(user=self.retailer)
        order_uuid = api.post(
            reverse('orders_api'),
            {'items': [{'product_id': self.stock.id, 'quantity': 2}]},
            format='json',
        ).data[0]['order_id']

        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )

        # PENDING, CONFIRMED, and PACKED orders hide Download/View Invoice and block direct invoice access
        for pre_ship_status in (
            Order.OrderStatus.PENDING,
            Order.OrderStatus.CONFIRMED,
            Order.OrderStatus.PACKED,
        ):
            if pre_ship_status != Order.OrderStatus.PENDING:
                api.force_authenticate(user=self.wholesaler)
                api.post(
                    reverse('order_status_api', kwargs={'order_id': order_uuid}),
                    {'status': pre_ship_status},
                    format='json',
                )
            detail = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order_uuid}))
            self.assertNotContains(detail, 'Download / View Invoice')
            self.assertContains(detail, 'Invoice Available After Shipping')

            inv_blocked = self.client.get(reverse('order_invoice', kwargs={'order_id': order_uuid}))
            self.assertEqual(inv_blocked.status_code, 302)
            inv_follow = self.client.get(reverse('order_invoice', kwargs={'order_id': order_uuid}), follow=True)
            self.assertContains(inv_follow, 'once the order is shipped')

        # Once status reaches SHIPPED, buyer sees the Invoice button and can open/download it
        api.force_authenticate(user=self.wholesaler)
        api.post(
            reverse('order_status_api', kwargs={'order_id': order_uuid}),
            {'status': Order.OrderStatus.SHIPPED},
            format='json',
        )
        detail_shipped = self.client.get(reverse('retailer_order_detail', kwargs={'order_id': order_uuid}))
        self.assertContains(detail_shipped, 'Download / View Invoice')
        inv_ok = self.client.get(reverse('order_invoice', kwargs={'order_id': order_uuid}))
        self.assertEqual(inv_ok.status_code, 200)
        self.assertContains(inv_ok, 'Download / Print PDF')

    def test_english_hindi_language_toggle_and_json_bundle(self):
        import json
        from django.conf import settings

        # JSON dictionary exists, is valid JSON, and covers both exact strings and dynamic patterns
        hi_path = settings.BASE_DIR / 'static' / 'i18n' / 'hi.json'
        self.assertTrue(hi_path.exists())
        hi_dict = json.loads(hi_path.read_text(encoding='utf-8'))
        for key in ('Dashboard', 'Orders', 'Cart', 'Sign In', 'Credit Ledger Balance', 'Download / View Invoice', 'Profile updated.', 'Cart cleared.'):
            self.assertIn(key, hi_dict['exact'])
            self.assertTrue(hi_dict['exact'][key])
        self.assertIn('City', hi_dict['placeholders'])
        self.assertGreater(len(hi_dict['patterns']), 10)
        import re
        for sample in (
            'Welcome back, City Mart Retail.',
            'Added 3 x Refined Sugar to cart.',
            'Placed 1 order(s) successfully!',
            'Delivery confirmed! Order #ABC12345 is now Completed.',
        ):
            self.assertTrue(
                any(re.search(pat, sample) for pat, _ in hi_dict['patterns']),
                f'Missing alert pattern coverage for: {sample}',
            )

        # Public landing and authenticated portals expose the EN | हिं toggle + i18n assets
        landing = self.client.get(reverse('home'))
        self.assertContains(landing, 'id="langToggleBtn"')
        self.assertContains(landing, 'static/i18n/hi.json')
        self.assertContains(landing, 'static/js/i18n.js')
        self.assertContains(landing, 'easymart_lang')

        self.client.post(
            reverse('login_page'),
            {'username': 'retailer1', 'password': 'StrongPassword123!'},
        )
        r_dash = self.client.get(reverse('retailer_dashboard'))
        self.assertContains(r_dash, 'id="langToggleBtn"')
