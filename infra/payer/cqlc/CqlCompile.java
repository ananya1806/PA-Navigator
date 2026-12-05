// Compiles CQL to ELM JSON with the exact translator the pinned reference payer ships (cql-to-elm 4.4.0),
// so what our CQL sidecar runs and what the payer runs come from one compiler.
//
// Usage: java -cp '<jars>/*:<classes>' CqlCompile <outDir> <file.cql | dir> [more ...]
//        java ... CqlCompile <outDir> --fhirhelpers      (emits the official FHIRHelpers 4.0.1 ELM)
// Every directory given (and every file's parent) is also a library source path for includes.
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.stream.Stream;

import org.cqframework.cql.cql2elm.CqlCompilerException;
import org.cqframework.cql.cql2elm.CqlCompilerOptions;
import org.cqframework.cql.cql2elm.CqlTranslator;
import org.cqframework.cql.cql2elm.DefaultLibrarySourceProvider;
import org.cqframework.cql.cql2elm.LibraryManager;
import org.cqframework.cql.cql2elm.ModelManager;
import org.cqframework.cql.cql2elm.quick.FhirLibrarySourceProvider;

public class CqlCompile {
    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("usage: CqlCompile <outDir> <file.cql|dir|--fhirhelpers> ...");
            System.exit(2);
        }
        Path out = Path.of(args[0]);
        Files.createDirectories(out);
        List<Path> files = new ArrayList<>();
        List<Path> dirs = new ArrayList<>();
        boolean helpers = false;
        for (int i = 1; i < args.length; i++) {
            if (args[i].equals("--fhirhelpers")) { helpers = true; continue; }
            Path p = Path.of(args[i]).toAbsolutePath();
            if (Files.isDirectory(p)) {
                dirs.add(p);
                try (Stream<Path> s = Files.list(p)) { s.filter(f -> f.toString().endsWith(".cql")).sorted().forEach(files::add); }
            } else {
                files.add(p);
                if (!dirs.contains(p.getParent())) dirs.add(p.getParent());
            }
        }
        CqlCompilerOptions options = CqlCompilerOptions.defaultOptions();
        LibraryManager lm = new LibraryManager(new ModelManager(), options);
        for (Path d : dirs) lm.getLibrarySourceLoader().registerProvider(
            new DefaultLibrarySourceProvider(kotlinx.io.files.PathsKt.Path(d.toString())));
        lm.getLibrarySourceLoader().registerProvider(new FhirLibrarySourceProvider());

        int failed = 0;
        if (helpers) {
            String src;
            try (var in = FhirLibrarySourceProvider.class.getResourceAsStream("/org/hl7/fhir/FHIRHelpers-4.0.1.cql")) {
                src = new String(in.readAllBytes());
            }
            failed += write(CqlTranslator.fromText(src, lm), out.resolve("FHIRHelpers-4.0.1.json"), "FHIRHelpers");
        }
        for (Path f : files) {
            String name = f.getFileName().toString().replaceFirst("\\.cql$", "");
            failed += write(CqlTranslator.fromFile(f.toString(), lm), out.resolve(name + ".json"), name);
        }
        System.exit(failed == 0 ? 0 : 1);
    }

    static int write(CqlTranslator t, Path dest, String name) throws Exception {
        List<CqlCompilerException> errors = t.getErrors();
        if (!errors.isEmpty()) {
            for (CqlCompilerException e : errors) {
                var loc = e.getLocator();
                System.err.printf("%s:%s %s%n", name, loc == null ? "?" : loc.getStartLine() + ":" + loc.getStartChar(), e.getMessage());
            }
            return 1;
        }
        Files.writeString(dest, t.toJson());
        System.out.println("compiled " + name + " -> " + dest);
        return 0;
    }
}
