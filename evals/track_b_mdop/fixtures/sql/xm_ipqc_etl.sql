-- 模拟 MDOP 典型 P0 缺陷：直写对外视图 dt_param + 硬编码测试库 mdop_ods_test
INSERT INTO dt_param
SELECT batch_no, cell_barcode, base_code, param_value
FROM mdop_ods_test.ods_param_raw;
