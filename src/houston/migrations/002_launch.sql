ALTER TABLE operations ADD COLUMN created_at REAL;
ALTER TABLE operations ADD COLUMN reservation_name TEXT;
ALTER TABLE runpod_pods ADD COLUMN gpu TEXT;
ALTER TABLE runpod_pods ADD COLUMN image TEXT;
ALTER TABLE runpod_pods ADD COLUMN disk_gb INTEGER;
ALTER TABLE runpod_pods ADD COLUMN idle_ttl_minutes INTEGER;
ALTER TABLE runpod_leases ADD COLUMN lease_id TEXT;
ALTER TABLE runpod_leases ADD COLUMN holder TEXT;
