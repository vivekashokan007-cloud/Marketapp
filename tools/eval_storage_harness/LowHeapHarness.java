import com.marketradar.app.EvaluationStore;
import java.io.*;
import java.lang.management.*;
import java.nio.file.*;
import java.util.*;

/**
 * R6 G5 evidence (SYNTHETIC): runs the REAL EvaluationStore.Migrator in a plain JVM with a tiny heap
 * (run with -Xmx32m) over files far larger than the heap and than one slice, at the real 8 s budget.
 * Prints bytes, wall time, runs, deadline pauses, per-run max, peak heap and the projected duty-cycled
 * wall time (gap = max(60 s, 9 x run)). Verifies every gz decompresses to the original SHA-256.
 * Usage: java -Xmx32m -cp <app classes>:<kotlin-stdlib> LowHeapHarness <dataDir> <journalDir>
 */
public class LowHeapHarness {
    public static void main(String[] a) throws Exception {
        File dir = new File(a[0]); File jdir = new File(a[1]);
        long budget = a.length > 2 ? Long.parseLong(a[2]) : 8000L;
        Map<String, String> want = new TreeMap<>(); Map<String, Long> sizes = new TreeMap<>();
        for (File f : Objects.requireNonNull(dir.listFiles())) {
            if (EvaluationStore.INSTANCE.getMIGRATABLE().matches(f.getName())) {
                want.put(f.getName(), EvaluationStore.INSTANCE.sha256Plain(f)); sizes.put(f.getName(), f.length());
            }
        }
        EvaluationStore.Config cfg = new EvaluationStore.Config(4 * 1024 * 1024, 256 * 1024, budget, 48L * 3600_000L, 7L, 4, 64L * 1024 * 1024);
        long wallNow = System.currentTimeMillis();
        int runs = 0, hits = 0, migrated = 0, errors = 0; long maxRun = 0, inBytes = 0, verified = 0, dutyWall = 0, peakHeap = 0;
        long t0 = System.nanoTime();
        MemoryMXBean mx = ManagementFactory.getMemoryMXBean();
        while (true) {
            EvaluationStore.Report r = EvaluationStore.Migrator.INSTANCE.runOnce(dir, jdir, "2026-11-29", d -> false,
                () -> System.nanoTime() / 1_000_000L, () -> wallNow, cfg, s -> kotlin.Unit.INSTANCE, () -> null);
            runs++; hits += r.getDeadlineHits(); migrated += r.getMigrated(); errors += r.getErrors();
            inBytes += r.getBytesCompressedIn(); verified += r.getBytesVerified();
            maxRun = Math.max(maxRun, r.getElapsedMs());
            dutyWall += r.getElapsedMs() + Math.max(2_000L, r.getElapsedMs()); // R7 night runner: sleep >= elapsed, min 2 s
            peakHeap = Math.max(peakHeap, mx.getHeapMemoryUsage().getUsed());
            if (r.getOutcome().equals("IDLE")) { String[] j = jdir.list(); if (j == null || j.length == 0) break; }
            if (runs > 100_000) throw new IllegalStateException("no progress");
        }
        long wall = (System.nanoTime() - t0) / 1_000_000L;
        long totalIn = 0, totalOut = 0;
        for (Map.Entry<String, String> e : want.entrySet()) {
            File plain = new File(dir, e.getKey()); File gz = new File(dir, e.getKey() + ".gz");
            if (plain.exists() || !gz.isFile()) throw new IllegalStateException("not migrated: " + e.getKey());
            String got = EvaluationStore.INSTANCE.sha256Gzip(gz);
            if (!got.equals(e.getValue())) throw new IllegalStateException("sha mismatch: " + e.getKey());
            totalIn += sizes.get(e.getKey()); totalOut += gz.length();
            System.out.printf("FILE %s plain_bytes=%d gz_bytes=%d ratio=%.3f sha256_verified=true%n", e.getKey(), sizes.get(e.getKey()), gz.length(), gz.length() / (double) sizes.get(e.getKey()));
        }
        System.out.printf("SUMMARY files=%d plain_bytes=%d gz_bytes=%d saved_bytes=%d ratio=%.3f runs=%d migrated=%d errors=%d deadline_pauses=%d " +
                "max_run_ms=%d budget_ms=%d compressed_in=%d verified=%d active_wall_ms=%d projected_duty_wall_ms=%d max_heap_mb=%d peak_heap_used_mb=%d%n",
            want.size(), totalIn, totalOut, totalIn - totalOut, totalOut / (double) Math.max(1, totalIn), runs, migrated, errors, hits,
            maxRun, budget, inBytes, verified, wall, dutyWall, Runtime.getRuntime().maxMemory() / 1048576, peakHeap / 1048576);
    }
}
