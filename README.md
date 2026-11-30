# Easy-Mart — B2B Wholesale & Retailer Platform

Easy-Mart is a mobile-first Django web application and REST API built for **Wholesalers** and **Retailers** operating across multiple cities and states. It replaces manual phone ordering with self-serve wholesale ordering, automated stock count maintenance, multi-city delivery tracking, payment & credit-ledger reconciliation, scannable shop QR codes, bidirectional restock/order/payment notifications, and order-history recommendations.

---

## Key Features

### Authentication, Role Isolation & Security Hardening
- **Two User Roles**: `WHOLESALER` and `RETAILER` ([`CustomUser`](online_store/models.py)).
- **JWT Auth + CSRF & Open-Redirect Protection**: Uses `djangorestframework-simplejwt` with `HttpOnly`, `SameSite=Lax` cookies (`JWTCookieMiddleware` & `JWTCookieAuthentication` in [`online_store/auth.py`](online_store/auth.py)) alongside `Authorization: Bearer <token>` headers for REST clients, refresh-token rotation & blacklisting on logout, `CSRFCheck` enforcement on cookie-authenticated DRF requests, and `safe_redirect_url` validation on `next` redirects.
- **Rate Limiting & Upload/Export Protections**:
  - DRF throttling (`AnonRateThrottle`, `UserRateThrottle`, and `ScopedRateThrottle` for `auth` endpoints) plus cache-backed brute-force throttling on web login and registration.
  - Read-only `store` ownership protection on `StockSerializer`, UUID-randomized payment proof filenames limited to `.jpg`, `.jpeg`, `.png`, `.webp`, `.pdf` (`<= 5 MB`), `.xlsx` zip-bomb & `<!DOCTYPE`/`<!ENTITY` XML guards, and CSV formula-injection neutralization on inventory exports.
- **Automatic Shop Setup**: Registering as a wholesaler automatically creates their initial [`StoreDetails`](online_store/models.py) storefront from their business profile.

### Wholesaler Portal
- **Stores, Multi-Category Wholesale Verticals, Transport-Mode + Multi-City Delivery Rates & Shop QR Codes**:
  - Support wholesalers and retailers across any trade vertical (`Plastic & Polymer Goods`, `Groceries & FMCG`, `Hardware & Building Materials`, `Electrical & Electronics`, `Textiles, Apparel & Footwear`, `Packaging & Paper Products`, `Pharmaceuticals & Medical Supplies`, and **custom categories** added during registration, profile updates, or per-store management) via [`CustomUser.business_category`](online_store/models.py) and [`StoreDetails`](online_store/models.py) (`business_category` + `additional_categories`).
  - Configure delivery fees and transit times by **transport vehicle / mode** (`Truck / Lorry`, `Mini Truck / Tempo`, `Delivery Van`, `Bus Parcel / Travels`, `Train / Rail Parcel`, `Courier / Express`, `Self Pickup`) alongside city/state coverage—or leave city/state blank for store-wide rates per transport mode ([`ServiceArea`](online_store/models.py), [`resolve_delivery_option`](online_store/services.py)).
  - View, print, and download each shop's **QR code** in **PNG** or **SVG** format (generated in pure Python by [`online_store/qr.py`](online_store/qr.py)).
  - Scanning the QR code redirects any retailer or customer straight to `/store/shop/<store_id>/` to browse that wholesaler's live products.
- **Stock Count Maintenance & Audit Trail**:
  - Add products manually, edit multiple product stock quantities together in one atomic click (`Update All Modified` / `bulk_adjust_stock` preserving active filters and scroll position), or bulk upload/update via **Excel (`.xlsx`)** or **CSV (`.csv`)** ([`import_stock_spreadsheet`](online_store/services.py))—no target-store selection required; flexible column aliases, currency symbols, and encodings (`utf-8`, `cp1252`, `latin-1`) are handled automatically.
  - Export current inventory to CSV, monitor low-stock alerts, and track every stock change (restock, order deduction, cancellation restore, damaged goods, discrepancy correction) in [`ProductAudit`](online_store/models.py).
- **Order Queues, Instant Auto-Filtering & Fuzzy Search**:
  - Dedicated queue chips on both Wholesaler and Retailer order pages (`Pending Approval`, `Packing & Dispatch`, `In Transit`, `Awaiting Confirmation`, `Verify Payments`, `Unsettled Dues` for wholesalers; `Active Orders`, `Confirm Delivery`, `Settle Dues`, `Credit Orders`, `Completed`, `Cancelled` for retailers).
  - Typo-tolerant **fuzzy search** ([`online_store/search.py`](online_store/search.py)) across products, SKUs, brands, shops, cities, and order/tracking IDs, with price-range (`min_price`/`max_price`), unit, MOQ, stock-state, and price/stock/total sort options across web views and `/store/api/products/`.
  - Auto-applying `data-auto-filter` forms immediately submit dropdown/checkbox changes and debounce search typing (`380ms`) while preserving input focus/caret position—no extra Filter click required.
- **Order & Logistics Management**:
  - Update order statuses across all 9 color-coded states (`PENDING`, `CONFIRMED`, `PACKED`, `SHIPPED`, `IN_TRANSIT`, `OUT_FOR_DELIVERY`, `DELIVERED`, plus terminal `COMPLETED` and `CANCELLED` states), select or switch the **transport vehicle / mode** with auto-filled route/vehicle delivery rates (atomically recalculating order `grand_total` and ledger `balance_due` via [`recalculate_order_payments`](online_store/services.py)), attach LR/tracking numbers, transport company, driver name/phone, vehicle number, current city/state, and ETA (validated against past dates on both web & API) ([`Shipment`](online_store/models.py)). Each state renders with its own distinct badge and timeline indicator colors on both Wholesaler and Retailer dashboards, order lists, order detail timelines, and invoices.
  - Cancelled and fully settled completed orders are strictly read-only (`View` only); **any completed order (credit or regular)** with an unsettled balance keeps the `Manage` payment ledger controls active until fully paid while keeping status and shipment locked.
- **Payment Ledger & Verification**:
  - SQL-aggregated receivables and collected totals (excluding cancelled orders), retailer-wise billed/paid/due ledger, UPI proof verification, and verified Cash/Cheque/Bank payment recording.

### Retailer Portal
- **Browse Multi-Category Wholesalers & Catalog**:
  - Filter registered wholesale shops and products by **trade category**, city, state, wholesaler, unit type, MOQ, price range, or fuzzy search on the retailer dashboard, `/store/retailer/shops/`, and `/store/retailer/catalog/`.
- **Cart, Multi-Wholesaler Checkout & Reordering**:
  - Add products respecting minimum order quantities (MOQ) and available stock, choose the **transport vehicle / mode** (Truck, Bus Parcel, Train, Courier, etc.) per wholesale store in the cart with live delivery-fee & total recalculation, and split multi-wholesaler carts into separate trackable orders with deterministic sorted row locking (`select_for_update`), duplicate-line merging, and atomic credit-limit locking.
  - One-click reorder from past orders, plus printable/downloadable tax invoices / delivery challans gated for buyers until the order status reaches **`SHIPPED`** (preventing premature invoice downloads while payments/settlements are still pending before dispatch).
- **Negative-Balance Credit Ledger (Allowed down to `-₹10,000`) & UPI-Only Proof**:
  - Every retailer account starts at `₹0.00` and is allowed to go negative down to **`-₹10,000.00`** (`credit_balance` / `min_credit_balance` on [`CustomUser`](online_store/models.py)) to defer payment at checkout or on unpaid orders; any owed or credit balance is highlighted in prominent **red as a negative amount (`-₹...`)** across the retailer dashboard, orders, payments ledger, and order detail pages so buyers always see what they owe wholesalers until settled.
  - Any order with an unsettled balance due retains a `Settle Ledger` button on the retailer dashboard, orders, payments, and order detail pages even after delivery completion; cancelled orders always show `₹0.00` balance due (`No Due`) and free the retailer's credit limit.
  - When submitting a payment, the proof/screenshot upload field is shown and accepted **only when `UPI` is selected**.
- **Two-Step Delivery Confirmation**:
  - Wholesalers mark orders `DELIVERED`, and retailers confirm receipt (`Confirm Delivery Received`) to transition the order to `COMPLETED`.
- **Bidirectional Alerts, Corner Notification Badges & Recommendations**:
  - Retailers receive [`Notification`](online_store/models.py) alerts whenever a wholesaler they previously ordered from adds new products or restocks existing ones (manually, via CSV/XLSX upload, or via API), as well as on order status updates, delivery, and payment verification/rejection.
  - Wholesalers receive alerts on new orders, payment submissions requiring verification, retailer delivery confirmations, and cancellations.
  - Navbar headings display **WhatsApp-style floating corner badges** (`.nav-badge`) whenever unread alerts, low-stock items, pending orders, or unsettled/unverified payments require action.
  - Bounded SQL + hybrid order-history recommendation engine ([`online_store/recommendations.py`](online_store/recommendations.py)) scores products by repeat-order frequency/recency, category/brand/store affinity, collaborative filtering, and local delivery coverage.

### Mobile-First Responsive UI
- **Mobile-First UI & Smart Defaults**:
  - Built with Django HTML templates ([`templates/`](templates/)) and minimalist responsive CSS ([`static/css/app.css`](static/css/app.css)) inspired by structured institutional web design (`#00629b` primary palette, sharp `4px`/`6px` architectural radii, clean flat underline top navigation, tablet/mobile collapse drawer, back-to-top navigation, centered minimalist landing overview, and clean slate footer). Features an **optimized English ↔ Hindi (`EN | हिं`) language toggle** backed by a single cacheable JSON dictionary ([`static/i18n/hi.json`](static/i18n/hi.json) + [`static/js/i18n.js`](static/js/i18n.js) covering templates, form placeholders, Django alert toasts, validation errors, and notifications — zero overhead in English default mode, `sessionStorage`-cached JSON loading and reversible `WeakMap` DOM translation when switched to Hindi), a **device-time-aware Light/Dark theme** (`Auto` switches automatically to Dark between 6:00 PM and 6:00 AM local time, with a manual `Auto / Dark / Light` navbar toggle), top-right profile menu with Google-style first-letter avatar photo (`ui-avatars.com` + inline initial fallback), shopping cart icon in the navbar, fixed mobile bottom navigation bar with floating badges, `100dvh` full-bleed sticky layout, 2×2 stat cards, live **Active Retail Buyers** counter, and a store-grouped **Order Summary & Checkout** cart screen with per-vehicle freight selection, quantity steppers, and GST breakdown.

---

## Tech Stack

- **Backend**: Python 3.12, Django 6.1.2, Django REST Framework 3.18.3
- **Auth**: `djangorestframework-simplejwt` 5.5.1 (`PyJWT` 2.15.1)
- **Database**: PostgreSQL (`psycopg2-binary` 2.9.13) configured via `.env` (with optional `DB_ENGINE=django.db.backends.sqlite3` override)
- **Configuration**: `python-dotenv` 1.2.4 reading environment variables from `.env`
- **Frontend**: Django HTML Templates + vanilla CSS (no external JS/CSS build step required)

---

## Project Structure

```text
easy-mart/
├── .env                        # Local PostgreSQL & Django environment configuration (gitignored)
├── easy_mart/                  # Django project settings & root URLs
├── online_store/
│   ├── api_views.py            # DRF REST API endpoints (throttled & concurrency-locked)
│   ├── auth.py                 # JWT cookie middleware, CSRF-enforced auth & safe redirect helpers
│   ├── context_processors.py   # SQL-aggregated navbar action counters (nav_badges)
│   ├── migrations/             # Schema migrations (indexes & DB CheckConstraints)
│   ├── models.py               # Users, Stores, ServiceAreas, Stock, Orders, Shipments, Payments, Audits, Notifications
│   ├── permissions.py          # IsWholesaler, IsRetailer, IsStoreOwner
│   ├── qr.py                   # Pure-Python QR code generator (SVG & PNG)
│   ├── recommendations.py      # Retailer order-history recommendation engine
│   ├── search.py               # Fuzzy search, stock/order filters, sort options & order queues
│   ├── serializer.py           # DRF serializers with read-only ownership fields
│   ├── services.py             # Transactional business logic, sorted locking, deferred emails & .xlsx/.csv importer
│   ├── tests.py                # End-to-end, concurrency & security test suite
│   ├── urls.py                 # Web & API routes under /store/
│   └── web_views.py            # Server-rendered HTML views
├── static/css/app.css          # Mobile-first stylesheet & corner badge styles
├── templates/                  # Django HTML templates (auth, wholesaler, retailer, shop, orders, notifications)
├── manage.py
└── requirements.txt
```

---

## Local Setup & Running

1. **Create and activate a virtual environment**
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```

2. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure `.env` (PostgreSQL)**
   Create a PostgreSQL database (for example `CREATE DATABASE easy_mart;`) and configure `.env` in the project root:
   ```env
   SECRET_KEY=replace-with-a-long-random-secret-key
   DEBUG=True
   ALLOWED_HOSTS=localhost,127.0.0.1

   DB_ENGINE=django.db.backends.postgresql
   DB_NAME=easy_mart
   DB_USER=postgres
   DB_PASSWORD=postgres
   DB_HOST=localhost
   DB_PORT=5432
   ```

4. **Apply database migrations**
   ```bash
   python manage.py migrate
   ```

5. **Create a superuser (optional, for `/admin/`)**
   ```bash
   python manage.py createsuperuser
   ```

6. **Run the development server**
   ```bash
   python manage.py runserver
   ```
   Open `http://127.0.0.1:8000/` in your browser (or via your local network IP on a mobile phone with `python manage.py runserver 0.0.0.0:8000`).

---

## Deploying to Vercel

- [easy_mart/settings.py](easy_mart/settings.py) automatically recognizes `easy-mart-beta.vercel.app`, `.vercel.app`, `VERCEL_URL`, `VERCEL_BRANCH_URL`, and `VERCEL_PROJECT_PRODUCTION_URL` in `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS` (with `https://`), and `CSRF_TRUSTED_ORIGINS`, configures `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')`, and sets `DISABLE_SERVER_SIDE_CURSORS = True` when using Supabase/PgBouncer transaction pooler URLs (`pgbouncer` / `supa` / port `6543`).
- In **Vercel Project Settings → Environment Variables**, configure:
  - `SECRET_KEY` (required when `DEBUG=False`)
  - `DEBUG=False`
  - `DATABASE_URL` or `POSTGRES_URL` (from a hosted PostgreSQL database such as Neon, Supabase, or Vercel Postgres; Vercel cannot connect to `localhost:5432`, and SSL query params like `?sslmode=require` are supported automatically)
  - Optional: `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `CORS_ALLOWED_ORIGINS`
- Run `DATABASE_URL="<your-non-pooling-postgres-url>" python manage.py migrate` once before serving traffic so tables exist on the hosted database.

---

## Bulk Stock Upload Format (`.xlsx` or `.csv`)

Wholesalers can upload `.xlsx` Excel sheets or `.csv` files (up to `5 MB`) directly from **Inventory → Bulk Upload** (or `POST /store/api/uploadviacsv/`).

| Column | Required | Notes / Accepted Aliases |
| --- | --- | --- |
| `product_name` | Yes | `product`, `item_name`, `item`, `name` |
| `category` | No | Defaults to `General` (`cat`) |
| `price` | No | Supports symbols/commas like `₹1,450.00` (`unit_price`, `rate`, `mrp`) |
| `capacity` | No | Defaults to `Standard` (`pack_size`, `size`, `weight`, `volume`) |
| `company_name` | No | Defaults to `Generic` (`company`, `brand`, `manufacturer`) |
| `available_stock_count` | No | Accepts integer or decimal like `30.0` (`stock`, `quantity`, `qty`, `count`) |
| `sku` | No | Auto-generated if blank; existing `(store, sku)` rows are updated (`item_code`, `code`) |
| `unit_type` | No | `BOX`, `CARTON`, `KG`, `LITER`, `PIECE`, `PACK` (`unit`) |
| `min_order_quantity` | No | Defaults to `1` (`moq`) |
| `low_stock_threshold` | No | Defaults to `10` (`threshold`) |
| `gst_rate` | No | Defaults to `0.00` (`gst`, `tax`, `tax_rate`) |

---

## Key Routes

### Web Views (`/store/`)
- **Auth & Shared**: `/store/`, `/store/login/`, `/store/register/`, `/store/logout/`, `/store/profile/`, `/store/notifications/`
- **QR Storefront**: `/store/shop/<store_id>/`
- **Wholesaler Portal**: `/store/wholesaler/`, `/store/wholesaler/stores/`, `/store/wholesaler/stores/<store_id>/qr/`, `/store/wholesaler/stores/<store_id>/qr/download/?format=png|svg`, `/store/wholesaler/inventory/`, `/store/wholesaler/inventory/export/`, `/store/wholesaler/inventory/audit/`, `/store/wholesaler/orders/`, `/store/wholesaler/orders/<order_id>/`, `/store/wholesaler/payments/`
- **Retailer Portal**: `/store/retailer/`, `/store/retailer/shops/`, `/store/retailer/catalog/`, `/store/retailer/cart/`, `/store/retailer/orders/`, `/store/retailer/orders/<order_id>/`, `/store/retailer/payments/`
- **Invoice**: `/store/orders/<order_id>/invoice/`

### REST API (`/store/api/` & `/api/token/`)
- **JWT Tokens**: `POST /api/token/`, `POST /api/token/refresh/`, `POST /store/api/register/`, `POST /store/api/login/`, `POST /store/api/logout/`, `GET/PATCH /store/api/profile/`
- **Stores & QR**: `GET/POST /store/api/stores/`, `GET/POST /store/api/stores/<store_id>/service-areas/`, `GET /store/api/stores/<store_id>/qr/download/`
- **Inventory & Audit**: `GET /store/api/products/`, `POST /store/api/uploadviacsv/`, `GET/PUT/PATCH /store/api/editproduct/<pk>/`, `GET /store/api/inventory/audit/`
- **Orders & Shipments**: `GET/POST /store/api/orders/`, `GET /store/api/orders/<order_id>/`, `POST /store/api/orders/<order_id>/status/`, `POST /store/api/orders/<order_id>/confirm-delivery/`, `POST /store/api/orders/<order_id>/use-credit/`, `PATCH /store/api/orders/<order_id>/shipment/`
- **Payments, Alerts & Recommendations**: `GET/POST /store/api/payments/`, `POST /store/api/payments/<payment_id>/verify/`, `GET/POST /store/api/notifications/`, `GET /store/api/recommendations/`

---

## Running Tests

```bash
python manage.py check
python manage.py test online_store -v 2
```
