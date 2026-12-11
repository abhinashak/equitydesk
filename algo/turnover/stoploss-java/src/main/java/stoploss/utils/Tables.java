package stoploss.utils;

import com.github.freva.asciitable.AsciiTable;
import com.github.freva.asciitable.Column;
import com.github.freva.asciitable.HorizontalAlign;

import java.util.Arrays;
import java.util.List;
import java.util.stream.Collectors;

/** Thin wrapper over com.github.freva:ascii-table (the closest thing to Python's tabulate). */
public final class Tables {
    public static boolean fancy = true;

    private Tables() { }

    /** @param align one char per column: 'L' or 'R' */
    public static void print(String title, String align, String[] headers, List<String[]> rows) {
        System.out.println();
        System.out.println(title + "  (" + rows.size() + " rows)");
        if (rows.isEmpty()) { System.out.println("  (no rows)"); return; }
        Column[] cols = new Column[headers.length];
        for (int i = 0; i < headers.length; i++) {
            cols[i] = new Column().header(headers[i]).headerAlign(HorizontalAlign.CENTER)
                    .dataAlign(align.charAt(i) == 'R' ? HorizontalAlign.RIGHT : HorizontalAlign.LEFT);
        }
        String[][] data = rows.toArray(new String[0][]);
        System.out.println(AsciiTable.getTable(fancy ? AsciiTable.FANCY_ASCII : AsciiTable.BASIC_ASCII, cols, data));
    }

    /**
     * Escape and format a CSV row.
     */
    public static void csv(String title, String align, String[] headers,  List<String[]> rows) {
        System.out.println();
        System.out.println(title + "  (" + rows.size() + " rows)");
        if (rows.isEmpty()) { System.out.println("  (no rows)"); return; }
        Column[] cols = new Column[headers.length];
        for (int i = 0; i < headers.length; i++) {
            cols[i] = new Column().header(headers[i]).headerAlign(HorizontalAlign.CENTER)
                    .dataAlign(align.charAt(i) == 'R' ? HorizontalAlign.RIGHT : HorizontalAlign.LEFT);
        }

        for ( String[] values : rows) {
            String aLine = Arrays.stream(values)
                    .map(value -> {
                        if (value == null) return "";

                        String escaped = value.replace("\"", "\"\"");

                        if (escaped.contains(",") || escaped.contains("\"")
                                || escaped.contains("\n") || escaped.contains("\r")) {
                            return "\"" + escaped + "\"";
                        }

                        return escaped;
                    })
                    .collect(Collectors.joining(","));
            System.out.println(aLine);
        }
    }

    public static String f1(double v) { return Double.isNaN(v) ? "" : String.format("%.1f", v); }
    public static String f2(double v) { return Double.isNaN(v) ? "" : String.format("%.2f", v); }
    public static String n0(double v) { return String.format("%,.0f", v); }
    public static String n2(double v) { return String.format("%,.2f", v); }
    public static String f2(Double v) { return v == null ? "" : f2(v.doubleValue()); }
}
