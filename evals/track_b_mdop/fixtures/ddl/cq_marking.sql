CREATE TABLE mdop_dt_marking (
    cell_barcode VARCHAR(64),
    product_batch_no VARCHAR(64),
    base_code VARCHAR(16),
    process_code VARCHAR(32),
    station_code VARCHAR(32),
    mark_code VARCHAR(64),
    mark_type VARCHAR(32),
    create_time DATETIME
) DUPLICATE KEY (cell_barcode, mark_code)
DISTRIBUTED BY HASH(cell_barcode) BUCKETS 8;
