-- The reduce: once every month has succeeded, one job reads all the monthly outputs back, writes the
-- mart to keep (the outputs of the run are deleted after 30 days), and shows the five best months.
-- ${PARTITIONS_OUTPUT}/year=…/month=…/part.parquet: `**` reaches every level.

COPY (
    SELECT * FROM read_parquet('${PARTITIONS_OUTPUT}/**/*.parquet')
    ORDER BY year, month, ship_mode
) TO 'gs://${DUCKLESS_BUCKET}/examples/marts/monthly_sales.parquet' (FORMAT parquet);

SELECT year, month, sum(orders) AS orders, round(sum(revenue)) AS revenue
FROM read_parquet('gs://${DUCKLESS_BUCKET}/examples/marts/monthly_sales.parquet')
GROUP BY ALL
ORDER BY revenue DESC
LIMIT 5;
