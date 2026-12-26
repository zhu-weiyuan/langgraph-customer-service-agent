-- 009_phone_catalog.sql
-- Structured Xiaomi / REDMI phone catalog (CN market) with temporal price semantics.
-- Idempotent: safe to apply repeatedly; never truncates existing RAG or runtime tables.

CREATE TABLE IF NOT EXISTS phone_models (
    model_id                      text PRIMARY KEY,
    parent_model_id               text REFERENCES phone_models(model_id) ON DELETE SET NULL,
    catalog_kind                  text NOT NULL DEFAULT 'base' CHECK (catalog_kind IN ('base', 'special_edition')),
    brand                         text NOT NULL,
    model_name                    text NOT NULL,
    series                        text NOT NULL,
    series_position               text NOT NULL DEFAULT '',
    aliases                       jsonb NOT NULL DEFAULT '[]'::jsonb,
    market                        text NOT NULL DEFAULT 'CN',
    network                       text NOT NULL DEFAULT '5G',
    channel_type                  text NOT NULL DEFAULT '公开零售',
    listing_type                  text NOT NULL DEFAULT '正式发布',
    release_date                  date,
    release_date_text             text NOT NULL,
    date_precision                text NOT NULL DEFAULT 'day' CHECK (date_precision IN ('day', 'month')),
    release_sort_date             date NOT NULL,
    in_window                     boolean NOT NULL DEFAULT true,
    form_factor                   text NOT NULL DEFAULT '',
    soc                           text NOT NULL,
    ram_storage_summary           text NOT NULL,
    display_summary               text NOT NULL,
    refresh_rate_hz               integer,
    battery_mah                   integer,
    wired_charge_w                integer,
    wireless_charge_w             integer,
    camera_summary                text NOT NULL DEFAULT '',
    protection_rating             text NOT NULL DEFAULT '',
    weight_g                      double precision,
    thickness_mm                  double precision,
    os_version                    text NOT NULL DEFAULT '',
    highlights                    jsonb NOT NULL DEFAULT '[]'::jsonb,
    target_scenarios              jsonb NOT NULL DEFAULT '[]'::jsonb,
    official_snapshot_price_cny   integer,
    price_snapshot_note           text NOT NULL DEFAULT '',
    price_source_url              text NOT NULL DEFAULT '',
    price_observed_at             date,
    official_spec_url             text,
    source_status                 text NOT NULL DEFAULT 'official_specs_page',
    source_urls                   jsonb NOT NULL DEFAULT '[]'::jsonb,
    notes                         text NOT NULL DEFAULT '',
    spec_excerpt                  text NOT NULL DEFAULT '',
    content_sha256                text NOT NULL DEFAULT '',
    created_at                    timestamptz NOT NULL DEFAULT now(),
    updated_at                    timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_phone_models_model_name ON phone_models (model_name);
CREATE INDEX IF NOT EXISTS idx_phone_models_brand ON phone_models (brand);
CREATE INDEX IF NOT EXISTS idx_phone_models_series ON phone_models (series);
CREATE INDEX IF NOT EXISTS idx_phone_models_release_sort ON phone_models (release_sort_date DESC);
CREATE INDEX IF NOT EXISTS idx_phone_models_parent ON phone_models (parent_model_id);
CREATE INDEX IF NOT EXISTS idx_phone_models_window ON phone_models (in_window, catalog_kind);

CREATE TABLE IF NOT EXISTS phone_variants (
    variant_id                 text PRIMARY KEY,
    model_id                   text NOT NULL REFERENCES phone_models(model_id) ON DELETE CASCADE,
    edition_name               text NOT NULL DEFAULT '标准版',
    ram_gb                     integer,
    storage_gb                 integer,
    storage_label              text NOT NULL,
    msrp_price_cny             integer,
    launch_deal_price_cny      integer,
    latest_verified_price_cny  integer,
    price_observed_at          date,
    is_special_edition         boolean NOT NULL DEFAULT false,
    price_note                 text NOT NULL DEFAULT '',
    source_url                 text NOT NULL DEFAULT '',
    updated_at                 timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_phone_variants_model ON phone_variants (model_id);
CREATE INDEX IF NOT EXISTS idx_phone_variants_prices ON phone_variants (model_id, msrp_price_cny, launch_deal_price_cny);
