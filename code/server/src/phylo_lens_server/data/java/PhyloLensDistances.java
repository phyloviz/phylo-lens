import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import pt.ist.phylolib.command.distance.Hamming;
import pt.ist.phylolib.data.dataset.Dataset;
import pt.ist.phylolib.data.dataset.Profile;
import pt.ist.phylolib.data.matrix.Matrix;
import pt.ist.phylolib.data.matrix.Symmetric;

/** Bridges PhyloLens' grouping and candidate index to PhyloLib's public APIs. */
public final class PhyloLensDistances {
    // Part of the subprocess interface used by phylolib.py.
    private static final int UNREPRESENTABLE_ALLELE_EXIT = 2;

    private static final class UnrepresentableAllele extends IllegalArgumentException {
        UnrepresentableAllele(int row, String locus) {
            super("PhyloLib cannot represent the allele in profile row " + row + ", locus "
                + locus + ". It requires an integer in the signed 32-bit range.");
        }
    }

    private record Pair(String source, String target) {}
    private record Block(String component, int start, List<Integer> alleles) {}

    private final String[] ids;
    private final List<List<Integer>> alleles;
    private final Matrix distances;
    private final int width;

    private PhyloLensDistances(Path input) throws IOException {
        List<Profile> profiles = new ArrayList<>();
        alleles = new ArrayList<>();
        try (var lines = Files.lines(input)) {
            var rows = lines.iterator();
            String[] header = rows.next().split("\\t", -1);
            width = header.length - 1;
            int row = 1;
            while (rows.hasNext()) {
                String[] fields = rows.next().split("\\t", -1);
                row++;
                if (fields.length != header.length) {
                    throw new IllegalArgumentException("Invalid normalized typing row width");
                }
                // The input contract encodes absence as an empty cell. The public
                // Profile API represents absence as null, including parse failures.
                Profile profile = new Profile(fields[0], Arrays.stream(fields, 1, fields.length));
                Integer[] values = new Integer[width];
                for (int locus = 0; locus < width; locus++) {
                    values[locus] = profile.locus(locus);
                    if (values[locus] == null && !fields[locus + 1].isEmpty()) {
                        throw new UnrepresentableAllele(row, header[locus + 1]);
                    }
                }
                alleles.add(Arrays.asList(values));
                profiles.add(profile);
            }
        }
        Dataset dataset = new Dataset(profiles);
        ids = dataset.ids();
        // The public Hamming API supplies a lazy matrix. Read only the entries needed.
        distances = new Hamming().process(dataset);
    }

    private Map<String, String> groupProfiles() {
        // A zero Hamming distance requires identical parsed values. Use that
        // signature to find a candidate, then let PhyloLib decide equivalence.
        Map<List<Integer>, Integer> firstBySignature = new HashMap<>();
        Map<Integer, String> groupIds = new HashMap<>();
        int[] groups = new int[ids.length];
        for (int row = 0; row < ids.length; row++) {
            Integer first = firstBySignature.putIfAbsent(alleles.get(row), row);
            int group = first != null && distances.distance(first, row) == 0 ? first : row;
            groups[row] = group;
            String id = ids[row];
            groupIds.merge(group, id, (left, right) -> left.compareTo(right) < 0 ? left : right);
        }
        Map<String, String> membership = new LinkedHashMap<>();
        for (int row = 0; row < ids.length; row++) {
            membership.put(ids[row], groupIds.get(groups[row]));
        }
        return membership;
    }

    private static void writeMembership(Path output, Map<String, String> membership) throws IOException {
        try (BufferedWriter writer = Files.newBufferedWriter(output)) {
            for (var entry : membership.entrySet()) {
                writeRow(writer, entry.getKey(), entry.getValue());
            }
        }
    }

    private Matrix distinctMatrix(String[] labels) {
        Map<String, Integer> rowsById = rowsById();
        int[] rows = Arrays.stream(labels).mapToInt(rowsById::get).toArray();
        return new Matrix(true, labels, (row, column) -> distances.distance(rows[row], rows[column]));
    }

    private Map<String, Integer> rowsById() {
        Map<String, Integer> rowsById = new HashMap<>();
        for (int row = 0; row < ids.length; row++) {
            rowsById.put(ids[row], row);
        }
        return rowsById;
    }

    private static void writeMatrix(Path output, Matrix matrix) throws IOException {
        try (BufferedWriter writer = Files.newBufferedWriter(output)) {
            new Symmetric().streamParse(matrix, writer);
        }
    }

    private Block block(String component, int row, int ordinal, int blocks) {
        int start = (int) ((long) ordinal * width / blocks);
        int end = (int) ((long) (ordinal + 1) * width / blocks);
        return new Block(component, start, alleles.get(row).subList(start, end));
    }

    private void writeConnections(Path context, Path output, int threshold, long limit) throws IOException {
        Map<String, String> owners = new HashMap<>();
        Set<Pair> treeEdges = new HashSet<>();
        try (var lines = Files.lines(context)) {
            for (var row : (Iterable<String>) lines::iterator) {
                String[] fields = row.split("\\t", -1);
                switch (fields[0]) {
                    case "node" -> owners.put(fields[1], fields[2]);
                    case "edge" -> treeEdges.add(new Pair(fields[1], fields[2]));
                    default -> throw new IllegalArgumentException("Invalid connection context");
                }
            }
        }
        // The layout already records which profiles represent its nodes. The
        // service has checked that the supplied table belongs to that layout.
        Map<String, Integer> rowsById = rowsById();
        if (!rowsById.keySet().containsAll(owners.keySet())) {
            throw new IllegalArgumentException("The prepared layout refers to an unknown profile");
        }
        List<String> sorted = owners.keySet().stream().sorted().toList();
        try (BufferedWriter writer = Files.newBufferedWriter(output)) {
            Map<Block, List<String>> index = new HashMap<>();
            boolean indexed = threshold < width;
            int blocks = indexed ? threshold + 1 : 0;
            if (indexed) {
                for (String id : sorted) {
                    String component = owners.get(id);
                    int row = rowsById.get(id);
                    for (int ordinal = 0; ordinal < blocks; ordinal++) {
                        Block key = block(component, row, ordinal, blocks);
                        if (!key.alleles().contains(null)) {
                            index.computeIfAbsent(key, ignored -> new ArrayList<>()).add(id);
                        }
                    }
                }
            }
            long count = 0;
            for (int row = 0; row < sorted.size(); row++) {
                String source = sorted.get(row);
                String component = owners.get(source);
                int sourceRow = rowsById.get(source);
                Iterable<String> candidates = indexed
                    ? indexedCandidates(source, component, sourceRow, blocks, index)
                    : sorted.subList(row + 1, sorted.size());
                for (String target : candidates) {
                    if (!component.equals(owners.get(target))
                        || treeEdges.contains(new Pair(source, target))) {
                        continue;
                    }
                    double distance = distances.distance(sourceRow, rowsById.get(target));
                    if (distance <= threshold) {
                        if (count == limit) {
                            writeRow(writer, "limit_exceeded");
                            return;
                        }
                        writeRow(writer, source, target, Double.toString(distance));
                        count++;
                    }
                }
            }
        }
    }

    private Set<String> indexedCandidates(String source, String component, int row,
                                         int blocks, Map<Block, List<String>> index) {
        // PhyloLib counts missing values as differences. A qualifying pair must
        // share at least one block with equal observed alleles at every locus.
        Set<String> candidates = new HashSet<>();
        for (int ordinal = 0; ordinal < blocks; ordinal++) {
            Block key = block(component, row, ordinal, blocks);
            for (String target : index.getOrDefault(key, List.of())) {
                if (source.compareTo(target) < 0) {
                    candidates.add(target);
                }
            }
        }
        return candidates;
    }

    private static void writeRow(BufferedWriter writer, String... columns) throws IOException {
        writer.write(String.join("\t", columns));
        writer.newLine();
    }

    public static void main(String[] args) throws IOException {
        PhyloLensDistances profiles;
        try {
            profiles = new PhyloLensDistances(Path.of(args[1]));
        } catch (UnrepresentableAllele error) {
            System.err.println(error.getMessage());
            System.exit(UNREPRESENTABLE_ALLELE_EXIT);
            return;
        }
        Path output = Path.of(args[2]);
        switch (args[0]) {
            case "groups" -> writeMembership(output, profiles.groupProfiles());
            case "full", "bounded" -> {
                Map<String, String> membership = profiles.groupProfiles();
                writeMembership(output, membership);
                String[] labels = membership.values().stream().distinct().toArray(String[]::new);
                if (labels.length > 1) {
                    Matrix matrix = args[0].equals("bounded")
                        ? profiles.distinctMatrix(labels) : profiles.distances;
                    writeMatrix(Path.of(args[3]), matrix);
                }
            }
            case "connections" -> profiles.writeConnections(
                Path.of(args[3]), output, Integer.parseInt(args[4]), Long.parseLong(args[5]));
            default -> throw new IllegalArgumentException("Unknown PhyloLens distance operation");
        }
    }
}
