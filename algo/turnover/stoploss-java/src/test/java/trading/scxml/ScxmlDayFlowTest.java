package trading.scxml;
import org.junit.jupiter.api.Test;
import trading.config.GateConfig;
import static org.junit.jupiter.api.Assertions.*;
class ScxmlDayFlowTest {
 @Test void immediateWinsOverScheduled() throws Exception {
   assertEquals(ScxmlDayFlow.Path.IMMEDIATE,new ScxmlDayFlow().route(true,true,true,GateConfig.defaults()));
 }
 @Test void scheduledRunsOnlyWithoutImmediate() throws Exception {
   assertEquals(ScxmlDayFlow.Path.SCHEDULED,new ScxmlDayFlow().route(false,true,true,GateConfig.defaults()));
 }
 @Test void blockedGateRoutesToNoAction() throws Exception {
   assertEquals(ScxmlDayFlow.Path.NO_ACTION,new ScxmlDayFlow().route(true,true,false,GateConfig.defaults()));
 }
}
