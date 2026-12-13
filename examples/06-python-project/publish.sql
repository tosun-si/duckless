-- Stage 3: the segments to GCS, and a summary for `duckless result`.
COPY customer_segment TO 'gs://${DUCKLESS_BUCKET}/examples/marts/customer_segment' (FORMAT parquet, OVERWRITE);

SELECT segment, count(*) AS customers, round(avg(spent)) AS avg_spent
FROM customer_segment
GROUP BY ALL
ORDER BY avg_spent DESC;
