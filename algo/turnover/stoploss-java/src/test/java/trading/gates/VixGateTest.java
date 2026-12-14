package trading.gates;

import org.junit.jupiter.api.Test;
import trading.config.GateConfig;
import java.time.LocalDate;
import java.util.NavigableMap;
import java.util.TreeMap;
import static org.junit.jupiter.api.Assertions.*;

class VixGateTest {
 @Test void portsSqlRisingVixRule() {
   NavigableMap<LocalDate,Double> s=new TreeMap<>(); LocalDate d=LocalDate.of(2026,1,1);
   for(int i=0;i<19;i++) s.put(d.plusDays(i),15d);
   s.put(d.plusDays(19),19.5d);
   var r=new VixGate().reading(s,d.plusDays(19),GateConfig.defaults());
   assertNotNull(r); assertTrue(r.riskOff()); assertEquals(.30,r.rocRise(),1e-9);
 }
 @Test void portsSqlOutsideBandRiskOnRule() {
   NavigableMap<LocalDate,Double> s=new TreeMap<>(); LocalDate d=LocalDate.of(2026,1,1);
   for(int i=0;i<20;i++) s.put(d.plusDays(i),14d);
   var r=new VixGate().reading(s,d.plusDays(19),GateConfig.defaults());
   assertFalse(r.riskOff());
 }
}
