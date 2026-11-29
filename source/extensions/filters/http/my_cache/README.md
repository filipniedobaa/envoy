## my_cache — RAM LRU cache s request coalescingem pro Envoy

HTTP filtr pro Envoy, který ukládá odpovědi do RAM a slučuje souběžné missy
(*request coalescing*): když stejný nenacachovaný objekt chce najednou mnoho
klientů (tzv. *thundering herd*), jde na origin jen jeden request. Odpověď se
všem čekajícím klientům streamuje už během stahování, každému jeho vlastní
rychlostí, a odpojení jednoho klienta ostatní nijak neovlivní.

**Důležité vlastnosti řešení**
- **Nikdo na nikoho nečeká.** Tělo odpovědi je v paměti jen jednou, v kusech ve kterých přišlo ve sdíleném bufferu. Každý klient z něj čte vlastním tempem a zastaví se na
  svém vlastním high-watermarku. Pomalý klient nezpomalí rychlé ani origin.
- **Zero-copy rozesílání.** Chunky ≥ 16 KiB dostávají všichni klienti jako
  odkazy na stejnou paměť. Zbývající kopie jsou jen při `onData` z upstream bufferu a  kernelu do socketu.
- **Stahování nepatří žádnému klientovi.** První request spustí `AsyncClient`
  fetch, který vlastní cache ne klient. Všichni sloučení klienti (followers) se chovají stejně. Žádný vztah leader X follower.

**Hlavní čísla** (baseline -> finální verze; i7-4770K, Envoy se 4 workery,
generátor zátěže na stejném PC; podrobnosti v sekci Výkon)
- 55 klientů na jednom 30 MiB missu, špička paměti: **1530 MiB -> 104 MiB**
- velké (30 MiB) hity, propustnost: **4,2 -> 6,9 GB/s**
- malé (1 KiB) hity: **~86k req/s** (HTTP/1.1), **~130k req/s** (HTTP/2)

**Nástroje:** 
- profilování: `perf` + FlameGraph 
- zátěž: `wrk` (HTTP/1.1), `h2load`(HTTP/2), `curl` (scénář s pomalými klienty) a `nighthawk` (latence v open-loop režimu).

---

## Jak to funguje

**Miss - první request, worker A**
1. `MyCacheFilter::decodeHeaders` zkontroluje request (`requestMayCache`).
   Requesty, které nejsou `GET` nebo mají header  `Cookie`, `Authorization`, `Range` nebo `If-*` jdou mimo cache (filtr vrátí `Continue`).
2. `MyCache::lookupOrFollow`nenajde záznam ani v cache mapě ani v mapě inflightů. Vytvoří nový inflight objekt.
3. `InFlight` otevře `AsyncClient` stream na origin. Filtr vrátí
   `StopIteration` a worker mezitím obsluhuje jiné requesty.
4. Všechny upstream callbacky běží na worker vlákně A a události **postuje** `InFlight` na worker každého followera (tedy i prvního klienta).
5. `onHeaders`: pokud `Content-Length` přesahuje `max_object_bytes`,`InFlight` se přepne
   do **push módu** kde se chunky jen přeposílají a neukládají a přestává přijímat nové followery. 
   Jinak (v **pull módu**) se chunky
   přidávají do append-only `SharedBody` a každý filtr si je táhá sám svým tempem.
6. `onComplete`: tělo se označí jako kompletní, záznam se vloží do cache,
   `InFlight` se odebere z mapy a teprve potom se informují followeři. Nový
   request tak vždy najde buď běžící fetch, nebo záznam v cache.
7. Chyba před hlavičkami -> 503 `Service Unavailable`
    chyba uprostřed těla -> reset streamů.

**Druhý request, worker B, během stahování:** vezme stejné zámky ve stejném
pořadí, najde `InFlight` a přidá se jako follower. Dostane kopii hlaviček a
ukazatel na `SharedBody` a dožene stahování od bajtu 0 vlastním tempem.

**Personalizovaná odpověď (`Set-Cookie`, `private`, `Vary`):** 
To se pozná až z hlaviček odpovědi. První klient odpověď dostane (tomu patří), ostatní followeři jsou
uvolněni (`onBypass`) a pošlou vlastní request přes router. Tedy nikdo nikdy nedostane odpověď, určenou pro někoho jiného.

**Životnost objektů:** Řídí se pravidlem **žádné volání napříč vlákny (workery)**.
Filtr patří jednomu workerovi a nemá zámky, takže na něj
`InFlight` nikdy nesahá přímo, jen přes `post()` na jeho dispatchera. Followery drží jako `weak_ptr` a postnutá funkce nejdřív ověří, že filtr ještě existuje a pak ještě kontroluje flag filtru `destroyed_` (okno mezi `onDestroy` a odloženým smazáním).
`InFlight` se v `onComplete` self-referencne pomocí `shared_from_this()`, protože odebráním z mapy inflightů může zmizet jeho poslední vlastník. 
Pořadí zámků je vždy
`cache_mutex_` -> `in_flight_mutex_` -> `InFlight::mutex_`. 
Mutex `SharedBody` je listový (pod ním se nebere žádný jiný).

---

## Designová rozhodnutí

**Fetch přes AsyncClient, ne přes stream prvního klienta:** Kdyby stahoval první klient svým normálním router streamem, musel by se při jeho odpojení volit nový leader a stahování restartovat (nebo případně nějaké složitější řešení s `Range` - tuto možnost jsem neprozkoumával). 
Kdyby odešli všichni, data by se zahodila, i když by o ně někdo hned požádal znovu. Router stream navíc má backpressure, takže pomalý první klient by zpomalil stahování pro všechny.
*Cena:* fetch pokračuje, i když už nikdo neposlouchá. Při překročení max_object_bytes_ vzniká ale plýtvání (více v **TODO**).

**Pull vs Push:** `AsyncClient` stream nejde pozastavit (taky nevýhoda designu). Kdyby tedy `InFlight` pushoval každý chunk každému filtru, buffer pomalého klienta by narostl na celý objekt a pamět by rostla s hranicí = velikost objektu x počet klientů. 
S pullem a sdíleným tělem je objekt v
paměti jen jednou. Toto jsem ověřil: **1530 MiB -> 104 MiB** (viz Výsledky). Push jsem použil jen pro objekty nad limit a klienta, který v něm zaostane o víc než `max_object_bytes` odpojím. 
Je to vědomý kompromis: 1.omezená paměť, 2.nikdy
nezpomalit origin, 3.všichni dostanou celou odpověď. 
Všechny tři najednou mít nelze.
Vybral jsem 1 a 2, s tím, že v push módu za to platí pomalý klient, který je odpojen.

**Jedna cache pro všechny workery.** Cache pro každého workera by byla bez zámků, ale každý populární objekt by se stahoval z originu až N× a byl uložený taky N×, takže by se do stejné RAM vešlo N× méně objektů a výrazně by kleslo hit ratio.
*Cena:* hit bere mutex a s LRU je každý read ve skutečnosti zápis, protože přesouváme na začátek seznamu.
Při 4 workerech a ~86k malých hitech/s zabraly zámky cache a SharedBody (absl::Mutex) ~0,2 % CPU a futex, tedy čekání na obsazený zámek, se vůbec neobjevil. Flame graf ale měří jen čas na CPU, čekání by ukázal až off-CPU profiling.

**Pravidla cachování.** Ukládá se jen `200`, s `max-age`/`s-maxage` (`s-maxage`
má přednost), bez `no-store`/`no-cache`/`private`/`Set-Cookie`. `Age` se
odečítá od životnosti a při hitu se posílá klientovi. Requesty s `Cookie`,
`Authorization`, `Range` a `If-*` cache obchází, protože bychom leakovali jejich hlavičky a nebo cacheovali nekompletní odpovědi.
Taky se neukládají odpovědi s `Vary` a trailery.

---

## Watermarky v HTTP/1, 2 a 3

**K čemu jsou:** Watermark buffery omezují, kolik dat se v proxy nahromadí pro
jedno spojení nebo stream, a předávají backpressure zpátky ke zdroji: když klient
nestíhá, má zpomalit i origin, místo toho aby rostla paměť.

Zadání nevyžadovalo, aby watermarky u sloučených requestů fungovaly; v mém
řešení fungují na straně klientů. Filtr dědí z `DownstreamWatermarkCallbacks`.
Při high watermarku přestane tahat data, při low watermarku postne `pull()`.
Post, protože callback může přijít uprostřed `encodeData`. Používá counter místo
boolu, protože stream může být na high watermarku z víc důvodů najednou.

Filtr nemusí rozlišovat verze HTTP: kodek každé verze převádí flow control svého
protokolu na stejné dva callbacky. Liší se jen to, co je spouští:

- **HTTP/1.1:** jeden stream na spojení, takže pomalý klient se propaguje přes TCP okno a přes náš kernel buffer až do Envoy write bufferu, který nás informuje callbacky.
- **HTTP/2:** víc streamů na jednom TCP spojení (multiplexing, odpovědi v libovolném pořadí). Pokud nestíhá celé TCP spojení (pomalý klient nebo ztracený paket), plní se společný write buffer a high watermark dostanou všechny streamy. Pokud nestíhá jen jeden stream, data čekají v jeho vlastním send bufferu a zastaví se jen ten stream.
- **HTTP/3 (QUIC):** běží nad UDP. QUIC si sám hlídá pořadí paketů, ale pro každý stream zvlášť, a stejně tak přiděluje okna každému streamu zvlášť. Ztracený paket zdrží jen svůj stream. Když se zaplní okno nebo send buffer jednoho streamu, high watermark zastaví jen ten stream. QUIC má ale i okno celého spojení a congestion control, takže když nestíhá spojení, zastaví se všechny streamy. 
HTTP/3 jsem netestoval.

U normálního proxy requestu router při high watermarku přestane číst z originu.
U sloučených requestů to nejde, protože jeden fetch obsluhuje mnoho klientů a jeden pomalý by pak brzdil všechny. (`AsyncClient` stream navíc pozastavit ani nejde).

Můj filtr proto backpressure zastaví u sebe: klient čeká, ale sdílený fetch pokračuje (viz *Pull vs Push* v designových rozhodnutích).

Aby šlo backpressure zachovat, držel bych  posuvné okno dat od nejpomalejšího
followera. Když by okno začlo být moc velké, nejpomalejší klienty bych odpojil od
sdíleného fetche a poslal je na origin s vlastním `Range` requestem od místa, kde
skončili. Pozastavitelný
`AsyncClient` stream by byl potřeba jen pro případ, kdy nestíhá velká část followerů.

---

## Výkon

**Metoda:** optimalizovaný build (`-c opt --copt=-g --copt=-fno-omit-frame-pointer`), každý scénář 3× -> medián, access log vypnutý.
Propustnost z `wrk`/`h2load` bez `perf`.
Latence z nighthawku v open-loop režimu (`--prefetch-connections`, pevné tempo, `--rps` je na worker klienta: 4 × 5000 = 20k req/s, 4 × 25 = 100 req/s).

**Před** = baseline `875301bf14` (kopírování chunků, bez watermarků a pull módu),
**po** = finální verze. Medián ze 3 běhů. "—" = neměřeno.

**Propustnost a paměť** (`bench.sh`)

| Scénář | Co testuje | Nástroj | Metrika | Před | Po | Změna |
|---|---|---|---|---|---|---|
| S1 | malé (1 KiB) hity, HTTP/1.1 | `wrk` | propustnost | 88,4k req/s | 85,6k req/s | −3 % (noisy) |
| S3 | malé (1 KiB) hity, HTTP/2 | `h2load` | propustnost | 121,5k req/s | 130,0k req/s | +7 % (noisy) |
| S2 | velké (30 MiB) hity | `wrk` | propustnost | 4,22 GB/s | **6,89 GB/s** | **+63 %** |
| | | | latence p99 | ~350 ms | ~133 ms | −62 % |
| | | | špička paměti Envoy | 613 MiB | 107 MiB | −83 % |
| S4 | 55 klientů (rychlí i pomalí) na jednom 30 MiB missu | `curl` | špička paměti Envoy | 1530 MiB (1409–1971) | **104 MiB** (stabilní) | **−93 %** |
| | | | čas rychlých klientů | 0,6 s | ≤ 0,1 s | ≥ 6× rychleji |

**Latence v open-loop režimu** (`nighthawk`, jen finální verze)

| Zátěž | p50 | p90 | p99 | p99.9 | max |
|---|---|---|---|---|---|
| 1 KiB, 20k req/s | 117 µs | 165 µs | ~191 µs | 262 µs | 3,8 ms |
| 30 MiB, 100 req/s (~3,1 GB/s) | 10,3 ms | — | 13,2 ms | 35 ms | — |

**Profil CPU** (`perf` + flame grafy)

| Scénář | Funkce | Před | Po |
|---|---|---|---|
| S2: velké hity | `memmove` ve filtru (kopie chunků) | 31 % | **0 %** |
| S2: velké hity | kopie jádra do socketu | — | ~43 % (teď hlavní zátěž) |
| S1: malé hity | podíl filtru celkem | 24,7 % | 24,7 % (práh 16 KiB nic nezhoršil) |

**Funkční testy** (`test_my_cache.py`): všechny prošly s 1 i 4 workery a
s výchozími i malými limity. Výstupy měření a flame grafy jsou v `results/`.

---

## Co bych změnil pro produkci / TODO

- **Revalidace**: (`If-None-Match`/`If-Modified-Since`, odpověď 304). Bez ní
  každá expirace znamená stáhnout celé tělo znovu. Pro CDN je to největší
  chybějící část.
  Coalescing to ale omezuje na jedno stažení na objekt.
- **Statistiky**: Přidal bych záznamy o počtech followerů a hit/miss.
- **Timeout**: Idle timeout mezi chunky. Teď je tam 30s na celý fetch, takže velký objekt na pomalém originu spadne.
- **Oversized objekty**:
    - s `Content-Length`: jsme v push módu a neukládáme do cache, když se tedy odpojí všichni followeři, měli bychom zastavit fetch. Tohodle jsem si všiml až když bylo vše hotové - jednoduchý fix.
    - bez `Content-Length`: teď jsou uložené v celé velikosti dokuď jsou potřeba. Jako řešení se nabízí posuvné okénko podle nejpomalejšího klienta.
- **`Vary`, `Range` z cache, HEAD, víc status kódů, `Expires`**, request
  `Cache-Control`.
- **Admission Policy**: Teď se ukládá každý cacheovatelný objekt. Mohli bychom například cachovat až na několikáty request, abychom se vyhnuli cachování odpovědí, které už nikdo nikdy chtít nebude.
- **Těla objektů zůstávají v paměti dokuď je někdo čtě**: Tyto objekty bychom mohli počítat do celkového objemu cache a odečíst až při zničení.

## Jak to škáluje

- **Víc jader a worker vláken**: Jedna cache už by nejspíš vytvořila congestion. Používáme totiž zapisovací zámky, takže i lookup by začal být bottleneck. Řešením by mohl být **sharding** podle hashe URL, nic by se neduplikovalo. Taky bychom místo eviction listu mohli použít něco jako CLOCK, kde nám na hity stačí ReadersLock a běžely by tedy paralelně.
- **Pouze RAM**: Ukládat můžeme i na disk, Envoy cache v2 tohle implementuje.

---

## Jak jsem pracoval

Celkem zhruba **55 hodin**: build na Linuxu a setup ~4-5h, studium
Envoye a HTTP cachování ~18-22h, psaní kódu, testování a debugging ~25-30h. Čísla jsou hrubé, protože jsem se učil za chodu.

Jako učitele jsem používal Clauda, který mi pomáhal hledat chyby v kompilaci a při logických chybách byl instruovaný jen napovídat. Testovací skript (`test_my_cache.py`) a benchmarkový skript (`bench.sh`) napsal Claude, já jsem dodal scénáře a výsledky jsme interpretovali společně. 
Claude taky vygeneroval parser `max-age` v `cacheability.cc` a `postToFollowers` funkci v `in_flight.cc`. Jsou označené.

---

## Build, spuštění, testy

```bash
# optimalizovaný build
bazel build -c opt --copt=-g --copt=-fno-omit-frame-pointer //source/exe:envoy-static
# spuštění (4 worker vlákna)
envoy -c envoy-bench.yaml --concurrency 4
# testy (obsahují i scénáře s malými limity, yaml a flagy musí sedět)
python3 test_my_cache.py
# benchmark (scénáře 1–4, --perf pro flame grafy)
CONFIG=~/envoy-bench.yaml ./bench.sh final --perf
# je taky potřeba vytvořit testovací soubory small.bin/mid.bin/large.bin
# například:
head -c 30M /dev/urandom > ~/origin/large.bin
```

Konfigurace filtru:

```yaml
- name: envoy.filters.http.my_cache
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.my_cache.v3.MyCache
    max_total_bytes: 268435456   # 256 MiB, výchozí
    max_object_bytes: 33554432   # 32 MiB, výchozí
```