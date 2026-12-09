#!/usr/bin/env bash
# Let JGit finish its filesystem timestamp measurement once and save it to
# ~/.config/jgit/config. Short Maven builds exit before the background
# measurement completes, which logs FileNotFoundException .git/.probe-*.
# The saved key contains the Java version: rerun after every JDK update.
# Usage: jgit-measure.sh [git-dir]   (default: a .git on the /srv/dsfxn filesystem)
set -euo pipefail
dir=${1:-/srv/dsfxn/share/10.dev/10.repos/gh-tb/micos-migration-project/.git}
repo=${MAVEN_LOCAL_REPO:-$HOME/.m2/repo-tieto}
jar() { find "$repo/$1" -name "$2" | sort -V | tail -1; }
cp="$(jar org/eclipse/jgit/org.eclipse.jgit 'org.eclipse.jgit-*.jar'):$(jar org/slf4j/slf4j-api 'slf4j-api-*.jar'):$(jar com/googlecode/javaewah 'JavaEWAH-*.jar')"
jshell --class-path "$cp" - 2>/dev/null <<EOF
import org.eclipse.jgit.util.FS;
FS.FileStoreAttributes.setBackground(false);
System.out.println(FS.FileStoreAttributes.get(java.nio.file.Path.of("$dir")));
/exit
EOF
find "$dir" -maxdepth 1 -name '.probe-*' -delete
cat ~/.config/jgit/config
