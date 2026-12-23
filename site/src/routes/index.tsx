import { createFileRoute } from "@tanstack/react-router";

export const Route = createFileRoute("/")({ component: Home });

const REPO = "https://github.com/lsdcapital/settag";

function Home() {
  return (
    <>
      <header className="bar">
        <div className="shell bar__inner">
          <span className="bar__mark">settag</span>
          <span className="bar__meta">
            <a href={`${REPO}/releases/latest`}>Latest release</a> · AGPL-3.0 · Python 3.10–3.14
          </span>
        </div>
      </header>

      <main>
        <section className="shell hero">
          <p className="eyebrow">Local analysis for DJ libraries</p>
          <h1 className="hero__title hero__title--sequence">
            <span className="hero__title-step">Analyze.</span>
            <span className="hero__title-step">Review.</span>
            <span className="hero__title-step hero__title-step--decision">You decide.</span>
          </h1>
          <p className="hero__lead">
            SetTag analyzes your tracks on your own machine: MAEST suggests genres, and
            Discogs-EffNet heads add mood, intensity, and optional instrument evidence. Changes wait
            in a staging list. You read the diff. You decide what lands.
          </p>

          <figure className="product-shot">
            <picture>
              <source
                media="(max-width: 38rem)"
                srcSet="/settag-review-narrow.svg"
                width={628}
                height={587}
              />
              <img
                src="/settag-review-wide.svg"
                width={1726}
                height={587}
                alt="SetTag terminal review screen showing synthetic demo tracks with staged genre changes, model evidence, and explicit write controls"
                fetchPriority="high"
              />
            </picture>
            <figcaption>
              Actual SetTag review screen with synthetic demo filenames · staged genre changes,
              model evidence, and write plans
            </figcaption>
          </figure>

          <div className="command">
            <code className="command__line">
              <span className="command__prompt">$ </span>uv tool install settag
            </code>
            <span className="command__note">macOS and Linux x86_64. No Windows.</span>
          </div>
        </section>

        <section className="band band--sunk">
          <div className="shell">
            <h2 className="section-label">How a run goes</h2>
            <div className="pipeline">
              <span className="pipeline__step">scan</span>
              <span className="pipeline__link" aria-hidden="true">
                ──
              </span>
              <span className="pipeline__step">analyze</span>
              <span className="pipeline__link" aria-hidden="true">
                ──
              </span>
              <span className="pipeline__step">stage</span>
              <span className="pipeline__link" aria-hidden="true">
                ──
              </span>
              <span className="pipeline__step">review</span>
              <span className="pipeline__link" aria-hidden="true">
                ──
              </span>
              <span className="pipeline__step pipeline__step--gated">write, on approval</span>
            </div>
            <p className="pipeline__note">
              Analysis and writing are separate steps, and only the last one touches your files.
              Re-running is cheap: SetTag records what it analyzed and with which settings, so
              unchanged tracks are skipped and changed ones are marked stale.
            </p>
          </div>
        </section>

        <section className="band">
          <div className="shell split">
            <div>
              <h2 className="block__title">What it reads</h2>
              <p className="block__body">
                MP3, AIFF, and WAV through ID3. FLAC through Vorbis comments. M4A, M4B, and MP4
                through MP4 atoms.
              </p>
              <p className="block__body">
                Tags are written with Mutagen in each container&rsquo;s native scheme, so the files
                stay readable by Rekordbox, Serato, and anything else that reads standard metadata.
              </p>
            </div>
            <div>
              <h2 className="block__title">What it runs</h2>
              <p className="block__body">
                MAEST for genre and Discogs-EffNet heads for mood and intensity by default.
                Instrument evidence is there when you ask for it.
              </p>
              <p className="block__body">
                Inference happens on your machine. Model files download once into{" "}
                <code>~/.cache/settag/models</code> and are checked against pinned SHA-256 digests
                before anything loads. Audio never leaves the machine. Enrichment sends only artist,
                title, ISRC, or a Beatport track ID to Beatport, and <code>--offline</code> turns
                that off.
              </p>
            </div>
          </div>
        </section>

        <section className="band band--sunk">
          <div className="shell">
            <h2 className="section-label">Install</h2>
            <p className="block__body">
              Install <a href="https://docs.astral.sh/uv/getting-started/installation/">uv</a>, then
              run these commands in your terminal. No repository checkout is needed.
            </p>
            <ol className="steps">
              <li>
                <code className="steps__line">$ uv tool install settag</code>
                <span className="steps__gloss">Needs Python 3.10–3.14.</span>
              </li>
              <li>
                <code className="steps__line">$ settag models download</code>
                <span className="steps__gloss">
                  Fetches the genre and mood models. Add{" "}
                  <code>--tasks genre,mood-theme,instrument,mood-aggressive</code> for instrument
                  too.
                </span>
              </li>
              <li>
                <code className="steps__line">$ settag ~/Music/crate</code>
                <span className="steps__gloss">
                  Scans your library. Select tracks to analyze, review suggestions, then approve
                  writes. Pass a single file or a whole directory.
                </span>
              </li>
            </ol>
            <p className="block__body">
              Genre, mood/theme, and intensity run by default. After downloading the instrument
              model, launch with <code>--tasks genre,mood-theme,instrument,mood-aggressive</code> to
              use all four tasks.
            </p>
            <p className="block__body">
              Already installed? Run <code>uv tool upgrade settag</code>, then{" "}
              <code>settag --version</code> to check. For pipx installations, use{" "}
              <code>pipx upgrade settag</code>.
            </p>
            <p className="block__body">
              <a href={`${REPO}#run-the-app`}>App usage guide</a> ·{" "}
              <a href={`${REPO}#plain-cli-mode`}>CLI examples</a> ·{" "}
              <a href={`${REPO}/releases/latest`}>Latest release</a>
            </p>

            <div className="table-scroll">
              <table className="table">
                <caption className="section-label">Platform support</caption>
                <thead>
                  <tr>
                    <th scope="col">Platform</th>
                    <th scope="col">Requirement</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td>macOS, Apple Silicon</td>
                    <td>macOS 15 (Sequoia) or newer</td>
                  </tr>
                  <tr>
                    <td>macOS, Intel</td>
                    <td>macOS 14 (Sonoma) or newer; macOS 15 on Python 3.14</td>
                  </tr>
                  <tr>
                    <td>Linux, x86_64</td>
                    <td>glibc 2.17 or newer</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p className="unsupported">
              Windows and Linux on ARM cannot run SetTag. The analysis backend,{" "}
              <code>essentia-tensorflow</code>, has never published wheels for either, and there is
              no source build worth attempting.
            </p>
          </div>
        </section>

        <section className="band">
          <div className="shell">
            <h2 className="block__title">Optional evidence for ranking experiments</h2>
            <p className="block__body">
              Export audio embeddings from a mood or instrument analysis to a separate JSONL file.
              The export writes no music tags and can support offline similarity and ranking
              experiments. SetTag is an optional, recommended evidence source for SetPath; SetPath
              can run independently. Embeddings are not yet used in its live ranking.
            </p>
            <p className="block__body">
              <a href={`${REPO}#optional-audio-evidence-for-ranking-experiments`}>
                Export commands and limitations
              </a>
            </p>
          </div>
        </section>

        <section className="band">
          <div className="shell">
            <h2 className="section-label">Before you use this at work</h2>
            <div className="notice">
              <p className="notice__body">
                SetTag itself is AGPL-3.0-only. The models are not SetTag&rsquo;s to license. UPF
                offers the Essentia model weights for non-commercial use, but its own documentation
                names the Creative Commons variant inconsistently, and the model metadata does not
                specify one at all.
              </p>
              <p className="notice__body">
                Personal, educational, and research use likely falls within those terms.
                Professional or revenue-generating use is not clearly permitted and may need
                separate permission from UPF, or a different analysis backend. Downloading the
                models yourself does not change their terms.
              </p>
              <p className="notice__body">
                <a href="https://essentia.upf.edu/licensing_information.html">
                  Essentia licensing information
                </a>{" "}
                · <a href={`${REPO}/blob/main/THIRD_PARTY_NOTICES.md`}>Third-party notices</a>
              </p>
            </div>
          </div>
        </section>
      </main>

      <footer className="shell foot">
        <a href={REPO}>Source</a>
        <a href={`${REPO}#run-the-app`}>Usage guide</a>
        <a href={`${REPO}/issues`}>Issues</a>
        <a href="mailto:hello@lsd.capital">hello@lsd.capital</a>
        <a href="https://pypi.org/project/settag/">PyPI</a>
        <a href={`${REPO}/blob/main/LICENSE`}>AGPL-3.0-only</a>
      </footer>
    </>
  );
}
