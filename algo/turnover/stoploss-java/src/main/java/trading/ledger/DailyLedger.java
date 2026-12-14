package trading.ledger;
import java.time.LocalDate; import java.util.*;
public final class DailyLedger {
 public record Snapshot(LocalDate date,double cash,double holdings,double equity,double interest,double desiredExposure,double appliedExposure){}
 private final NavigableMap<LocalDate,Snapshot> rows=new TreeMap<>();
 public void put(Snapshot s){rows.put(s.date(),s);} public NavigableMap<LocalDate,Snapshot> rows(){return Collections.unmodifiableNavigableMap(rows);}
}
