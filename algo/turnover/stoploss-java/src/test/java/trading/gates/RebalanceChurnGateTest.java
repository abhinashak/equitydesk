package trading.gates;
import org.junit.jupiter.api.Test;
import java.time.LocalDate;
import static org.junit.jupiter.api.Assertions.*;
class RebalanceChurnGateTest {
 @Test void churnIsRealGateButForcedAfterTwoSkips() {
   var g=new RebalanceChurnGate(); var last=LocalDate.of(2026,1,1); var today=last.plusDays(2);
   assertFalse(g.evaluate(true,last,today,0,2,5).allowed());
   assertFalse(g.evaluate(true,last,today,1,2,5).allowed());
   assertTrue(g.evaluate(true,last,today,2,2,5).allowed());
 }
}
