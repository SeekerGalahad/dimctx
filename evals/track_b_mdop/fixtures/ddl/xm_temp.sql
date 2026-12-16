CREATE TABLE dt_temp_station (
    station_code VARCHAR(32),
    station_name VARCHAR(64),
    create_time DATETIME
) DUPLICATE KEY (station_code)
DISTRIBUTED BY HASH(station_code) BUCKETS 4;
