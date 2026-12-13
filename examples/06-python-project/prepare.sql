-- Stage 1: what each customer spent, kept in the session for the next stages.
CREATE TABLE customer_spend AS
SELECT o_custkey AS customer_id, sum(o_totalprice) AS spent
FROM read_parquet('gs://${DUCKLESS_BUCKET}/examples/raw/orders/*.parquet')
GROUP BY ALL;
