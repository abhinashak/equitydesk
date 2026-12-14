package trading.engine;

import trading.clock.TradingClock;
import java.time.LocalDate;
import java.util.*;
import java.util.function.Function;

/** Same engine loop for replay and live/today mode; only the clock supplies different dates. */
public final class TradingRunner {
 private TradingRunner(){}
 public static List<TradingEngine.DayResult> run(TradingClock clock, Function<LocalDate,DayInput> input,
                                                  TradingEngine engine, TradingEngine.GttManager gtt) throws Exception {
   List<TradingEngine.DayResult> out=new ArrayList<>();
   for(LocalDate date:clock) {
     DayInput day=input.apply(date);
     if(day==null) throw new IllegalStateException("No market input for clock date "+date);
     if(!day.date().equals(date)) throw new IllegalStateException("Provider returned "+day.date()+" for clock date "+date);
     out.add(engine.process(day,gtt));
   }
   return List.copyOf(out);
 }
}
