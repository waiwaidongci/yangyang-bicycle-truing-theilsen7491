-- 先松调辐帽配对试验：配对设计、工时台账、许可时间线与新法单对账。

CREATE TABLE trials (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    source_run_id uuid REFERENCES runs(id),
    dataset_id uuid REFERENCES datasets(id),
    seed integer NOT NULL,
    missing_hours_low numeric(6,2) NOT NULL DEFAULT 0,
    missing_hours_high numeric(6,2) NOT NULL DEFAULT 3,
    design jsonb NOT NULL CHECK (jsonb_typeof(design) = 'object'),
    report jsonb,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','active','halted')),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE trial_rims (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id uuid NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    rim_id text NOT NULL,
    pair_id text NOT NULL,
    bench_kind text NOT NULL,
    estimate_minutes numeric(10,2) NOT NULL CHECK (estimate_minutes >= 0),
    lottery_side text NOT NULL CHECK (lottery_side IN ('left','right')),
    assigned_method text NOT NULL CHECK (assigned_method IN ('new','old')),
    actual_method text CHECK (actual_method IN ('new','old')),
    switched boolean NOT NULL DEFAULT false,
    out_of_range boolean NOT NULL DEFAULT false,
    UNIQUE (trial_id, rim_id)
);

CREATE TABLE trial_switch_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id uuid NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    rim_id text NOT NULL,
    from_method text NOT NULL CHECK (from_method IN ('new','old')),
    to_method text NOT NULL CHECK (to_method IN ('new','old')),
    at timestamptz NOT NULL DEFAULT now(),
    note text NOT NULL DEFAULT '',
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 工时回传与晚到更正共用台账；kind 区分首次回传与更正，latest 视图取每条轮的最新值。
CREATE TABLE trial_work_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id uuid NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    rim_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('return','correction')),
    minutes numeric(8,2) NOT NULL CHECK (minutes >= 0 AND minutes <= 1440),
    previous_minutes numeric(8,2) CHECK (previous_minutes >= 0),
    note text NOT NULL DEFAULT '',
    recorded_at timestamptz NOT NULL DEFAULT now(),
    actor_id uuid REFERENCES users(id)
);

CREATE TABLE trial_permission_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id uuid NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    type text NOT NULL CHECK (type IN ('grant','revoke')),
    at timestamptz NOT NULL,
    reason text NOT NULL,
    ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (trial_id, type, at, ref)
);

CREATE TABLE trial_orders (
    id uuid PRIMARY KEY,
    trial_id uuid NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    order_no text NOT NULL UNIQUE,
    pair_id text NOT NULL,
    rim_id text NOT NULL,
    assigned_method text NOT NULL DEFAULT 'new' CHECK (assigned_method = 'new'),
    status text NOT NULL CHECK (status IN
        ('issued','claimed','started','confirmed','needs_review','voided')),
    issued_at timestamptz NOT NULL,
    claimed_at timestamptz,
    started_at timestamptz,
    offline boolean NOT NULL DEFAULT false,
    reconciled_at timestamptz,
    reconciliation text CHECK (reconciliation IN ('confirmed','needs_review')),
    review_decision text CHECK (review_decision IN ('confirm_original','void_order')),
    review_note text,
    reviewed_by uuid REFERENCES users(id),
    reviewed_at timestamptz,
    created_by uuid REFERENCES users(id),
    UNIQUE (trial_id, rim_id)
);

CREATE INDEX trial_rims_trial_pair ON trial_rims (trial_id, pair_id, id);
CREATE INDEX trial_switch_trial ON trial_switch_events (trial_id, rim_id, id);
CREATE INDEX trial_work_trial_rim ON trial_work_entries (trial_id, rim_id, id);
CREATE INDEX trial_permission_trial ON trial_permission_events (trial_id, at, id);
CREATE INDEX trial_orders_trial ON trial_orders (trial_id, status, order_no);
