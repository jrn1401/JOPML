# Sicherheit

Bitte melde vermutete Sicherheitslücken in Jaron's OP Makro Launcher **vertraulich** – nicht als öffentliches Issue:
über [GitHub › Security › Report a vulnerability](https://github.com/jrn1401/JOPML/security/advisories/new)
oder die Kontaktadresse im [Impressum](docs/impressum.html).

Hilfreich sind: Version (`Einstellungen › Info`), Betriebssystem, Schritte zum Nachvollziehen und deine Kontaktmöglichkeit.
Wir bestätigen den Eingang in der Regel innerhalb von 72 Stunden und melden aktiv ausgenutzte Lücken
im Rahmen des EU Cyber Resilience Act fristgerecht.

## Updates prüfen

Jede Version auf GitHub hat eine Datei `SHA256SUMS.txt`. Prüfen unter Windows (PowerShell):

```
Get-FileHash .\JaronsOPMakro.exe -Algorithm SHA256
```

Der Launcher selbst installiert ein Update nur, wenn es über HTTPS kommt und seine SHA-256-Prüfsumme stimmt.
