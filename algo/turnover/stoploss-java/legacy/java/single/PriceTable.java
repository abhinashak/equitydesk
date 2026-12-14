package single;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.DayOfWeek;
import java.time.LocalDate;
import java.util.*;

/** The price table: the single source of truth for "value of anything on any day". */
public final class PriceTable {
    private final List<Bar> bars;
    private final Map<LocalDate, Integer> index = new HashMap<>();

    public PriceTable(Collection<Bar> input) {
        TreeMap<LocalDate, Bar> sorted = new TreeMap<>();
        for (Bar b : input) sorted.put(b.date(), b);
        this.bars = new ArrayList<>(sorted.values());
        for (int i = 0; i < bars.size(); i++) index.put(bars.get(i).date(), i);
    }

    public int size() { return bars.size(); }
    public Bar get(int i) { return bars.get(i); }
    public Bar bar(LocalDate d) { return bars.get(indexOf(d)); }
    public double close(LocalDate d) { return bar(d).close(); }

    public int indexOf(LocalDate d) {
        Integer i = index.get(d);
        if (i == null) throw new NoSuchElementException("No price for " + d);
        return i;
    }

    private static int pick(Map<String, Integer> col, String... names) {
        for (String n : names) if (col.containsKey(n)) return col.get(n);
        return -1;
    }

}
