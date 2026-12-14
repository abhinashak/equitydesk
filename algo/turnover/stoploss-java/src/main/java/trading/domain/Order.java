package trading.domain;
import java.time.LocalDate;
public record Order(LocalDate date, String symbol, Side side, double shares, double price, double amount, double fees, String reason) {
 public enum Side { BUY, SELL }
 public Order(LocalDate date,String symbol,Side side,double shares,double price,double amount,String reason) {
   this(date,symbol,side,shares,price,amount,0,reason);
 }
}
