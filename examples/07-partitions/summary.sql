-- Once every month succeeded, one job reads all the monthly marts back: the five best months.
--   duckless run examples/07-partitions/summary.sql -m n2-standard-2

SELECT year, month, sum(orders) AS orders, round(sum(revenue)) AS revenue
FROM read_parquet('gs://${DUCKLESS_BUCKET}/examples/marts/monthly_sales/*/*/part.parquet')
GROUP BY ALL
ORDER BY revenue DESC
LIMIT 5;
