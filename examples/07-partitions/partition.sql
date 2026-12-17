-- Sales of the seed data (00-seed), written once partitioned by year and month: what an upstream
-- pipeline would drop, a directory per month.
--   duckless run examples/07-partitions/partition.sql -m n2-standard-4

COPY (
    SELECT
        o.o_orderkey,
        o.o_orderdate,
        o.o_orderpriority,
        l.l_shipmode,
        l.l_extendedprice * (1 - l.l_discount) AS revenue,
        year(o.o_orderdate)                    AS year,
        month(o.o_orderdate)                   AS month
    FROM read_parquet('gs://${DUCKLESS_BUCKET}/examples/raw/lineitem/*.parquet') l
    JOIN read_parquet('gs://${DUCKLESS_BUCKET}/examples/raw/orders/*.parquet') o ON o.o_orderkey = l.l_orderkey
) TO 'gs://${DUCKLESS_BUCKET}/examples/raw/sales' (FORMAT parquet, PARTITION_BY (year, month), OVERWRITE);

SELECT count(DISTINCT (year(o_orderdate), month(o_orderdate))) AS months
FROM read_parquet('gs://${DUCKLESS_BUCKET}/examples/raw/orders/*.parquet');
