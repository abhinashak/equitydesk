import duckdb

from utils.db_utils import get_connection


# --------------------------------------------------
# Slab boundaries
# Lower inclusive, upper exclusive.
# 16 * price_slab + volume_slab
# --------------------------------------------------

PRICE_BOUNDS = [
    -5, -3, -2, -1, -0.75, -0.30, -0.15,
    0, 0.15, 0.30, 0.75, 1, 2, 3, 5
]

# Volume thresholds are 20 times price thresholds.
VOLUME_BOUNDS = [x * 20 for x in PRICE_BOUNDS]


def get_percentage_columns(con):
    """Discover all p_hh_mi_pct and v_hh_mi_pct columns."""

    rows = con.execute(
        "DESCRIBE pct_candles_15m"
    ).fetchall()

    price_columns = []
    volume_columns = []

    for row in rows:
        column = row[0]

        if (
                column.startswith("p_")
                and column.endswith("_pct")
        ):
            price_columns.append(column)

        elif (
                column.startswith("v_")
                and column.endswith("_pct")
        ):
            volume_columns.append(column)

    return price_columns, volume_columns


def slab_expression(column, bounds):
    """Build a CASE expression that preserves NULL."""

    cases = []

    for slab, boundary in enumerate(bounds):
        cases.append(
            f"WHEN {column} < {boundary} THEN {slab}"
        )

    return f"""
        CASE
            WHEN {column} IS NULL THEN NULL
            {' '.join(cases)}
            ELSE 15
        END AS {column}
    """


def __main():

    con = get_connection()

    price_columns, volume_columns = get_percentage_columns(con)

    print(f"Price columns found  : {len(price_columns)}")
    print(f"Volume columns found : {len(volume_columns)}")

    # Keep all non-percentage columns unchanged.
    all_columns = con.execute(
        "DESCRIBE pct_candles_15m"
    ).fetchall()

    metadata_columns = [
        row[0]
        for row in all_columns
        if row[0] not in price_columns + volume_columns
    ]

    expressions = [
        f'"{column}"'
        for column in metadata_columns
    ]

    expressions.extend(
        slab_expression(column, PRICE_BOUNDS)
        for column in price_columns
    )

    expressions.extend(
        slab_expression(column, VOLUME_BOUNDS)
        for column in volume_columns
    )

    sql = f"""
        CREATE OR REPLACE view pct_candles_15m_slabs AS
        SELECT
            {', '.join(expressions)}
        FROM pct_candles_15m
    """

    print(sql)

    con.execute(sql)

def main():
    __main()