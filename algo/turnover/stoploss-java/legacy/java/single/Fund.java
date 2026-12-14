package single;

import java.time.LocalDate;
import java.util.*;

/** Cash account: only DEPOSIT / WITHDRAW entries, each carrying the running balance. */
public final class Fund {
    public enum Type { DEPOSIT, WITHDRAW }

    public record Entry(int id, LocalDate date, Type type, double amount, double balance, String note) { }

    private final List<Entry> entries = new ArrayList<>();
    private final TreeMap<LocalDate, Double> endOfDayBalance = new TreeMap<>();
    private double balance;

    public Entry deposit(LocalDate d, double amount, String note) { return post(d, Type.DEPOSIT, amount, note); }

    public Entry withdraw(LocalDate d, double amount, String note) { return post(d, Type.WITHDRAW, amount, note); }

    private Entry post(LocalDate d, Type type, double amount, String note) {
        if (amount <= 0) throw new IllegalArgumentException("Amount must be positive: " + amount);
        if (!entries.isEmpty() && d.isBefore(entries.get(entries.size() - 1).date()))
            throw new IllegalStateException("Fund entries must be posted in date order");
        if (type == Type.WITHDRAW && amount > balance + 1e-6)
            throw new IllegalStateException(String.format("Insufficient funds on %s: need %.2f, have %.2f", d, amount, balance));
        balance += (type == Type.DEPOSIT) ? amount : -amount;
        Entry e = new Entry(entries.size() + 1, d, type, amount, balance, note);
        entries.add(e);
        endOfDayBalance.put(d, balance);
        return e;
    }

    public double balance() { return balance; }

    /** Closing cash balance on the given day (carries forward from the last posting). */
    public double balanceAsOf(LocalDate d) {
        Map.Entry<LocalDate, Double> e = endOfDayBalance.floorEntry(d);
        return e == null ? 0.0 : e.getValue();
    }

    public List<Entry> entries() { return Collections.unmodifiableList(entries); }
}
