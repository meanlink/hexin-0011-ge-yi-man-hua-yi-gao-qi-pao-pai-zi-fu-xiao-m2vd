CREATE TABLE inspection_claims (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    edition_id integer NOT NULL REFERENCES press_editions(id),
    claimed_by text NOT NULL,
    requested_count integer NOT NULL CHECK (requested_count BETWEEN 1 AND 500),
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'delivered', 'expired', 'voided')),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);

CREATE INDEX inspection_claims_edition ON inspection_claims(edition_id, id);
CREATE INDEX inspection_claims_open
    ON inspection_claims(edition_id, claimed_by) WHERE status = 'open';

CREATE TABLE inspection_claim_items (
    claim_id bigint NOT NULL REFERENCES inspection_claims(id) ON DELETE CASCADE,
    proof_id integer NOT NULL,
    balloon_id integer NOT NULL,
    page_no integer NOT NULL CHECK (page_no > 0),
    spill_probability real CHECK (spill_probability BETWEEN 0 AND 1),
    selection text NOT NULL CHECK (selection IN ('page_leader', 'probability_fill')),
    state text NOT NULL DEFAULT 'claimed'
        CHECK (state IN ('claimed', 'measured', 'expired', 'voided')),
    active boolean NOT NULL DEFAULT true,
    late boolean NOT NULL DEFAULT false,
    measured_at timestamptz,
    PRIMARY KEY (claim_id, proof_id, balloon_id),
    FOREIGN KEY (proof_id, balloon_id) REFERENCES proof_items(proof_id, balloon_id)
);

-- At most one live hold on a balloon per print.  Allocation takes the edition
-- row lock, and this partial unique index is the hard backstop, so two
-- simultaneous claim requests can never be handed the same balloon.
CREATE UNIQUE INDEX inspection_claim_items_live
    ON inspection_claim_items(proof_id, balloon_id) WHERE active;
CREATE INDEX inspection_claim_items_proof ON inspection_claim_items(proof_id);

CREATE TABLE inspection_late_measurements (
    claim_id bigint NOT NULL,
    proof_id integer NOT NULL,
    balloon_id integer NOT NULL,
    late_ink_width_mm real NOT NULL CHECK (late_ink_width_mm BETWEEN 0.1 AND 300),
    late_ink_height_mm real NOT NULL CHECK (late_ink_height_mm BETWEEN 0.1 AND 300),
    late_proof_scale real NOT NULL CHECK (late_proof_scale BETWEEN 0.5 AND 2),
    late_corner_spill boolean NOT NULL,
    late_review_note text NOT NULL,
    late_measured_by text NOT NULL,
    late_measured_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (claim_id, proof_id, balloon_id),
    FOREIGN KEY (claim_id, proof_id, balloon_id)
        REFERENCES inspection_claim_items(claim_id, proof_id, balloon_id)
);

ALTER TABLE ink_measurements
    ADD COLUMN inspection_claim_id bigint REFERENCES inspection_claims(id);
