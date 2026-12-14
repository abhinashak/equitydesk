package trading.ledger;
import trading.domain.Order; import java.util.*;
/** Append-only executions with exact quantity, traded value, price and reason. */
public final class TradeLedger {
 private final List<Order> orders=new ArrayList<>();
 public void append(Order o){orders.add(o);} public List<Order> orders(){return List.copyOf(orders);}
}
