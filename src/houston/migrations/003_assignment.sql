ALTER TABLE runpod_pods ADD COLUMN requested_gpu TEXT;
ALTER TABLE runpod_pods ADD COLUMN actual_gpu TEXT;
ALTER TABLE runpod_pods ADD COLUMN quarantined_at REAL;
ALTER TABLE runpod_pods ADD COLUMN quarantine_reason TEXT;
ALTER TABLE runpod_pods ADD COLUMN quarantined_by TEXT;
ALTER TABLE runpod_leases ADD COLUMN requested_gpu TEXT;
ALTER TABLE runpod_leases ADD COLUMN actual_gpu TEXT;
