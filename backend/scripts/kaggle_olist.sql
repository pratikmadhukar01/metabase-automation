-- Kaggle "Brazilian E-Commerce Public Dataset by Olist" (9 tables, ~1.5M rows) into analytics_db, schema kaggle.
-- Real data for testing the assistant. The sample data in public is not touched. Run again to reload from scratch.
-- 1. docker cp <folder with the 9 CSV files>/. bi_postgres:/tmp/kaggle_olist
-- 2. docker exec -i bi_postgres psql -U admin -d analytics_db -v ON_ERROR_STOP=1 < backend/scripts/kaggle_olist.sql
-- 3. Metabase: Admin > Databases > Analytics DB > Sync database schema now

BEGIN;
DROP SCHEMA IF EXISTS kaggle CASCADE;
CREATE SCHEMA kaggle;
COMMENT ON SCHEMA kaggle IS 'Olist e-commerce (Brazil, 2016-2018) from Kaggle: real data for testing';

CREATE TABLE kaggle.customers (
    customer_id text PRIMARY KEY,
    customer_unique_id text NOT NULL,
    customer_zip_code_prefix text,
    customer_city text,
    customer_state text
);
CREATE TABLE kaggle.sellers (
    seller_id text PRIMARY KEY,
    seller_zip_code_prefix text,
    seller_city text,
    seller_state text
);
CREATE TABLE kaggle.category_names (
    product_category_name text PRIMARY KEY,
    product_category_name_english text
);
CREATE TABLE kaggle.products (
    product_id text PRIMARY KEY,
    product_category_name text,
    product_name_length int,  -- "lenght" in the file
    product_description_length int,
    product_photos_qty int,
    product_weight_g int,
    product_length_cm int,
    product_height_cm int,
    product_width_cm int
);
CREATE TABLE kaggle.orders (
    order_id text PRIMARY KEY,
    customer_id text REFERENCES kaggle.customers,
    order_status text,
    order_purchase_timestamp timestamp,
    order_approved_at timestamp,
    order_delivered_carrier_date timestamp,
    order_delivered_customer_date timestamp,
    order_estimated_delivery_date timestamp
);
CREATE TABLE kaggle.order_items (
    order_id text REFERENCES kaggle.orders,
    order_item_id int,
    product_id text REFERENCES kaggle.products,
    seller_id text REFERENCES kaggle.sellers,
    shipping_limit_date timestamp,
    price numeric(10, 2),
    freight_value numeric(10, 2),
    PRIMARY KEY (order_id, order_item_id)
);
CREATE TABLE kaggle.order_payments (
    order_id text REFERENCES kaggle.orders,
    payment_sequential int,
    payment_type text,
    payment_installments int,
    payment_value numeric(10, 2)
);
CREATE TABLE kaggle.order_reviews (  -- a review id can repeat across orders in this dataset: no primary key
    review_id text,
    order_id text REFERENCES kaggle.orders,
    review_score int,
    review_comment_title text,
    review_comment_message text,
    review_creation_date timestamp,
    review_answer_timestamp timestamp
);
CREATE TABLE kaggle.geolocation (
    geolocation_zip_code_prefix text,
    geolocation_lat double precision,
    geolocation_lng double precision,
    geolocation_city text,
    geolocation_state text
);

\copy kaggle.customers FROM '/tmp/kaggle_olist/olist_customers_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.sellers FROM '/tmp/kaggle_olist/olist_sellers_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.category_names FROM '/tmp/kaggle_olist/product_category_name_translation.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.products FROM '/tmp/kaggle_olist/olist_products_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.orders FROM '/tmp/kaggle_olist/olist_orders_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.order_items FROM '/tmp/kaggle_olist/olist_order_items_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.order_payments FROM '/tmp/kaggle_olist/olist_order_payments_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.order_reviews FROM '/tmp/kaggle_olist/olist_order_reviews_dataset.csv' WITH (FORMAT csv, HEADER true)
\copy kaggle.geolocation FROM '/tmp/kaggle_olist/olist_geolocation_dataset.csv' WITH (FORMAT csv, HEADER true)

-- joins and date charts stay fast
CREATE INDEX ON kaggle.orders (customer_id);
CREATE INDEX ON kaggle.orders (order_purchase_timestamp);
CREATE INDEX ON kaggle.order_items (product_id);
CREATE INDEX ON kaggle.order_items (seller_id);
CREATE INDEX ON kaggle.order_payments (order_id);
CREATE INDEX ON kaggle.order_reviews (order_id);
CREATE INDEX ON kaggle.geolocation (geolocation_zip_code_prefix);

-- Metabase reads it as metabase_reader: read only
GRANT USAGE ON SCHEMA kaggle TO metabase_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA kaggle TO metabase_reader;
ANALYZE kaggle.customers, kaggle.sellers, kaggle.category_names, kaggle.products, kaggle.orders,
    kaggle.order_items, kaggle.order_payments, kaggle.order_reviews, kaggle.geolocation;
COMMIT;
