-- One month of sales, aggregated by ship mode. Run once per month, 8 machines at a time, then the
-- reduce once every month has succeeded:
--   duckless run examples/07-partitions/monthly.sql \
--     --partitions "gs://$DUCKLESS_BUCKET/examples/raw/sales/year=*/month=*" --workers 8 -m n2-standard-2 \
--     --reduce examples/07-partitions/summary.sql
-- ${PARTITION} is the month's directory, ${PARTITION_YEAR} and ${PARTITION_MONTH} its keys.

COPY (
    SELECT
        ${PARTITION_YEAR}::INTEGER       AS year,
        ${PARTITION_MONTH}::INTEGER      AS month,
        l_shipmode                       AS ship_mode,
        count(DISTINCT o_orderkey)       AS orders,
        round(sum(revenue), 2)           AS revenue
    FROM read_parquet('${PARTITION}/*.parquet')
    GROUP BY ALL
    ORDER BY ship_mode
) TO '${PARTITION_OUTPUT}/part.parquet' (FORMAT parquet);
-- ${PARTITION_OUTPUT}: the month's directory in the run, for the reduce. One file at a fixed path:
-- running the month again replaces it.

SELECT '${PARTITION_NAME}' AS partition, count(*) AS lines
FROM read_parquet('${PARTITION}/*.parquet');
