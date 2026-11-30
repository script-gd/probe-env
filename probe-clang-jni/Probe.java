import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Base64;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

/** Controlled JNI test harness, with no Java JSON-library dependencies. */
public final class Probe {
    public record Result(int code, boolean canRunAgain, byte[] diagnostics) {}

    public static native Result invoke(int op, byte[][] args);

    private static boolean matches(String expected, Result result) {
        return switch (expected) {
            case "ok" -> result.code() == 0 && result.canRunAgain();
            case "snapshot" -> result.code() == 0 && result.canRunAgain()
                    && result.diagnostics().length != 0;
            case "error" -> result.code() != 0 && result.canRunAgain()
                    && result.diagnostics().length != 0;
            case "fatal" -> result.code() != 0 && !result.canRunAgain();
            case "poisoned" -> result.code() == -100 && !result.canRunAgain();
            default -> throw new IllegalArgumentException("unknown expectation: " + expected);
        };
    }

    // Do not multiplex machine-readable results with HotSpot/native logs.
    // LLVM or VM background threads may print asynchronously, even halfway
    // through a stdout line. Each result is durable before the next JNI call.
    private static void record(BufferedWriter out, String line) throws IOException {
        out.write(line);
        out.newLine();
        out.flush();
    }

    private static int executePlan(Path file, BufferedWriter protocol) throws IOException {
        List<String> lines = Files.readAllLines(file, StandardCharsets.UTF_8);
        int failures = 0;
        int cases = 0;
        Base64.Decoder decoder = Base64.getDecoder();
        Base64.Encoder encoder = Base64.getEncoder();

        for (String line : lines) {
            if (line.isBlank()) continue;
            String[] fields = line.split("\t", -1);
            if (fields.length < 3) throw new IllegalArgumentException("truncated plan");
            String label = fields[0];
            int op = Integer.parseInt(fields[1]);
            String expected = fields[2];
            byte[][] args = new byte[fields.length - 3][];
            for (int i = 3; i < fields.length; ++i) {
                args[i - 3] = decoder.decode(fields[i]);
            }

            ++cases;
            System.out.println("JNI_START\t" + label);
            System.out.flush();
            Result result = invoke(op, args);
            if (result == null || result.diagnostics() == null)
                throw new IllegalStateException("missing native result for " + label);

            record(protocol, "JNI_RESULT\t" + label + "\t" + result.code() + "\t"
                    + result.canRunAgain() + "\t" + encoder.encodeToString(result.diagnostics()));
            boolean passed = matches(expected, result);
            String check = (passed ? "JNI_CASE_OK\t" : "JNI_CASE_FAIL\t") + label;
            record(protocol, check);
            System.out.println(check);
            System.out.flush();
            if (!passed) ++failures;
        }

        String alive = "JAVA_ALIVE\t" + cases + "\t" + failures;
        record(protocol, alive);
        System.out.println(alive);
        System.out.flush();
        return failures;
    }

    // Exercise ordinary Java JIT, allocations, exception handling and GC
    // concurrently with native work. No native signal is deliberately raised.
    private static final class Stress implements AutoCloseable {
        private final AtomicBoolean stop = new AtomicBoolean();
        private final Thread thread;
        private volatile long iterations, nullChecks, gcRequests, checksum;

        private static int read(int[] array) { return array[0]; }

        Stress() {
            thread = Thread.ofPlatform().daemon().name("java-stress").start(() -> {
                long nextGc = System.nanoTime();
                while (!stop.get()) {
                    int[] array = new int[2048];
                    array[0] = (int) iterations;
                    checksum += read(array);
                    try {
                        read(null);
                    } catch (NullPointerException expected) {
                        ++nullChecks;
                    }
                    ++iterations;
                    if (System.nanoTime() >= nextGc) {
                        System.gc();
                        ++gcRequests;
                        nextGc = System.nanoTime() + 250_000_000L;
                    }
                }
            });
        }

        @Override public void close() {
            stop.set(true);
            try { thread.join(); }
            catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException(e);
            }
        }

        String result() {
            return "JAVA_STRESS\t" + iterations + "\t" + nullChecks
                    + "\t" + gcRequests + "\t" + checksum;
        }
    }

    public static void main(String[] args) throws IOException {
        if (args.length != 3)
            throw new IllegalArgumentException("usage: Probe NATIVE_LIBRARY PLAN PROTOCOL");
        Path library = Path.of(args[0]).toAbsolutePath().normalize();
        int failures;
        try (BufferedWriter protocol = Files.newBufferedWriter(Path.of(args[2]), StandardCharsets.UTF_8)) {
            System.load(library.toString());
            if (Boolean.getBoolean("gdcc.probe.stress")) {
                Stress stress = new Stress();
                try (stress) {
                    failures = executePlan(Path.of(args[1]), protocol);
                }
                record(protocol, stress.result());
                System.out.println(stress.result());
            } else {
                failures = executePlan(Path.of(args[1]), protocol);
            }
        }
        if (failures != 0) System.exit(1);
    }
}
