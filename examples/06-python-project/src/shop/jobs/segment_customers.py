"""Stage 2: one segment per customer, from the `customer_spend` table stage 1 left in the session.

duckless run prepare.sql shop.jobs.segment_customers publish.sql --code src
"""

from duckless_runtime import connect, log

from shop.segments import segment_case


def main() -> None:
    con = connect()  # the job's session: customer_spend is there
    con.sql(
        "CREATE TABLE customer_segment AS "
        f"SELECT customer_id, spent, {segment_case('spent')} AS segment FROM customer_spend"
    )
    counts = con.sql("SELECT segment, count(*) FROM customer_segment GROUP BY ALL").fetchall()
    log("customers_segmented", **dict(counts))


if __name__ == "__main__":
    main()
