-- Richer sample business data for analytics_db: customers, products, order items, and ~3,000 more orders.
--
-- Run once, as admin (from the project folder):
--   docker exec -i bi_postgres psql -U admin -d analytics_db -v ON_ERROR_STOP=1 < backend/scripts/sample_data.sql
--
-- What it does (all in one transaction: if anything fails, nothing changes):
--   * new tables customers, products, order_items (real foreign keys, so Metabase sees how they link)
--   * orders gets two new columns: customer_id and status (delivered / cancelled / returned)
--   * ~3,000 new orders from Jan 2025 to Dec 2026, each with 1-3 products
--   * every order's amount becomes the sum of its items (this also changes the 5 old test orders)
--   * metabase_reader (Metabase's read-only login) may read the new tables
-- Nothing is deleted. Running it a second time stops at once ("relation customers already exists").

BEGIN;

SELECT setseed(0.42);  -- the same "random" data every time it is run on a fresh database

-- ---------------------------------------------------------------- customers
CREATE TABLE customers (
    id          serial PRIMARY KEY,
    name        varchar(100) NOT NULL,
    city        varchar(50)  NOT NULL,
    segment     varchar(20)  NOT NULL,   -- Retail or Business
    signup_date date         NOT NULL
);

INSERT INTO customers (name, city, segment, signup_date)
SELECT (ARRAY['Aarav','Diya','Vihaan','Ananya','Arjun','Isha','Kabir','Meera','Rohan','Sara',
              'Aditya','Kavya','Ishaan','Nisha','Dev','Pooja'])[1 + floor(random() * 16)::int]
       || ' ' ||
       (ARRAY['Sharma','Patel','Iyer','Reddy','Gupta','Nair','Kulkarni','Singh','Mehta','Das',
              'Joshi','Rao'])[1 + floor(random() * 12)::int],
       (ARRAY['Mumbai','Mumbai','Pune','Delhi','Delhi','Bengaluru','Bengaluru',
              'Chennai','Hyderabad'])[1 + floor(random() * 9)::int],
       CASE WHEN random() < 0.75 THEN 'Retail' ELSE 'Business' END,
       date '2024-06-01' + floor(random() * 550)::int
FROM generate_series(1, 400);

-- ---------------------------------------------------------------- products
CREATE TABLE products (
    id       serial PRIMARY KEY,
    name     varchar(100)  NOT NULL,
    category varchar(50)   NOT NULL,
    price    numeric(10,2) NOT NULL
);

INSERT INTO products (name, category, price) VALUES
    ('Smartphone X1',          'Electronics', 18999),
    ('Wireless Earbuds',       'Electronics',  2499),
    ('Laptop Pro 14',          'Electronics', 64999),
    ('Smart Watch',            'Electronics',  5999),
    ('Mixer Grinder',          'Home',         3499),
    ('Air Fryer',              'Home',         6999),
    ('Bedsheet Set',           'Home',         1299),
    ('Cotton Kurta',           'Fashion',       899),
    ('Running Shoes',          'Fashion',      3299),
    ('Denim Jacket',           'Fashion',      2199),
    ('Basmati Rice 5kg',       'Grocery',       649),
    ('Cold-Pressed Oil 1L',    'Grocery',       329),
    ('Masala Tea 500g',        'Grocery',       249),
    ('Data Science Handbook',  'Books',         799),
    ('Indian History Atlas',   'Books',        1199);

-- ---------------------------------------------------------------- orders: link to customers, add a status
ALTER TABLE orders ADD COLUMN customer_id integer REFERENCES customers(id);
ALTER TABLE orders ADD COLUMN status varchar(20) NOT NULL DEFAULT 'delivered';

UPDATE orders SET customer_id = 1 + floor(random() * 400)::int;  -- the old test orders get a customer too

INSERT INTO orders (customer_id, city, payment_mode, amount, created_at, status)
SELECT c.id,
       c.city,                                   -- an order ships to its customer's city
       x.payment_mode,
       0,                                        -- filled in from the items below
       GREATEST(c.signup_date, x.day),           -- never before the customer signed up
       x.status
FROM (
    SELECT 1 + floor(random() * 400)::int AS customer_id,
           (ARRAY['UPI','UPI','UPI','Card','Card','COD'])[1 + floor(random() * 6)::int] AS payment_mode,
           date '2025-01-01' + floor(random() * (date '2026-12-10' - date '2025-01-01'))::int AS day,
           CASE WHEN random() < 0.88 THEN 'delivered'
                WHEN random() < 0.5  THEN 'cancelled'
                ELSE 'returned' END AS status
    FROM generate_series(1, 3000)
) x
JOIN customers c ON c.id = x.customer_id;

ALTER TABLE orders ALTER COLUMN customer_id SET NOT NULL;

-- ---------------------------------------------------------------- order_items: 1-3 different products per order
CREATE TABLE order_items (
    id         serial PRIMARY KEY,
    order_id   integer       NOT NULL REFERENCES orders(id),
    product_id integer       NOT NULL REFERENCES products(id),
    quantity   integer       NOT NULL CHECK (quantity > 0),
    unit_price numeric(10,2) NOT NULL
);

INSERT INTO order_items (order_id, product_id, quantity, unit_price)
SELECT o.id, p.id, 1 + floor(random() * 3)::int, p.price
FROM orders o
CROSS JOIN LATERAL (
    SELECT id, price
    FROM products
    ORDER BY md5(random()::text || o.id)      -- uses o.id, so each order gets its own pick
    LIMIT 1 + floor(random() * 3)::int
) p;

UPDATE orders o
SET amount = s.total
FROM (SELECT order_id, SUM(quantity * unit_price) AS total FROM order_items GROUP BY order_id) s
WHERE s.order_id = o.id;

CREATE INDEX orders_customer_id_idx      ON orders (customer_id);
CREATE INDEX order_items_order_id_idx    ON order_items (order_id);
CREATE INDEX order_items_product_id_idx  ON order_items (product_id);

-- ---------------------------------------------------------------- Metabase's read-only login may read them
GRANT SELECT ON customers, products, order_items TO metabase_reader;

COMMIT;

-- Quick look afterwards (optional):
--   SELECT status, count(*), sum(amount) FROM orders GROUP BY status;
--   SELECT p.category, sum(i.quantity) FROM order_items i JOIN products p ON p.id = i.product_id GROUP BY 1;
