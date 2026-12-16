CREATE TABLE mdop_dt_material_trace_batch (
    product_batch_no VARCHAR(64),
    supplier_batch_no VARCHAR(64),
    material_batch_no VARCHAR(64),
    base_code VARCHAR(16),
    material_code VARCHAR(64),
    supplier_code VARCHAR(64),
    process_code VARCHAR(32),
    create_time DATETIME
) DUPLICATE KEY (product_batch_no, supplier_batch_no)
DISTRIBUTED BY HASH(product_batch_no) BUCKETS 4;
