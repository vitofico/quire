import java.time.LocalDate

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.aboutlibraries)
}

// Static version. Source of truth: gradle.properties (VERSION_NAME, VERSION_CODE).
// CI bumps these on every push to main; local devs see the most recent release.
val appVersionName = providers.gradleProperty("VERSION_NAME").get().also { name ->
    require(Regex("[0-9]{4}\\.[0-9]{2}\\.[0-9]{2}\\.[1-9][0-9]*").matches(name)) {
        "VERSION_NAME must use CalVer YYYY.MM.DD.<run>, starting at run 1."
    }
    val date = name.split('.').take(3).joinToString("-")
    require(!date.startsWith("0000") && runCatching { LocalDate.parse(date) }.isSuccess) {
        "VERSION_NAME must contain a valid calendar date."
    }
}
val appVersionCode = providers.gradleProperty("VERSION_CODE").get().let { raw ->
    require(Regex("[1-9][0-9]*").matches(raw)) { "VERSION_CODE must be a positive integer." }
    raw.toIntOrNull()?.takeIf { it <= 2_100_000_000 }
        ?: throw GradleException("VERSION_CODE must be from 1 to 2100000000.")
}
val releaseSigningNames = listOf(
    "QUIRE_RELEASE_KEYSTORE", "QUIRE_RELEASE_KEYSTORE_PASSWORD",
    "QUIRE_RELEASE_KEY_ALIAS", "QUIRE_RELEASE_KEY_PASSWORD",
)
val hasReleaseSigning = releaseSigningNames.any { !System.getenv(it).isNullOrBlank() }
if (hasReleaseSigning) {
    require(releaseSigningNames.all { !System.getenv(it).isNullOrBlank() }) {
        "Set all four QUIRE_RELEASE signing variables, or leave all unset for an unsigned release."
    }
}

// AboutLibraries' build-time collector is not reproducible: it scans whatever
// dependency configurations happen to be resolvable in a given build, so the
// generated license JSON (res/raw/aboutlibraries.json, obfuscated to res/M7.json
// by resource shrinking) varies by environment — debug/test artifacts leak in
// locally while F-Droid's isolated builder under-collects. That made F-Droid's
// reproducible-build verification fail on the res/M7.json contents.
//
// Fix: don't generate the resource at build time. We check in a pre-generated,
// release-only JSON and package that fixed file, so every builder (dev, CI,
// F-Droid) embeds byte-identical bytes. `LibrariesContainer` in LicensesScreen
// reads R.raw.aboutlibraries, which resolves to the committed file.
//
// Regenerate after changing dependencies (CI enforces this — see the
// "AboutLibraries JSON drift check" step in android-ci.yaml). exportPath is
// resolved relative to this module, so `src/main/res/raw` lands the file at
// app/src/main/res/raw/aboutlibraries.json:
//   scripts/dgradle :app:exportLibraryDefinitions \
//     -PaboutLibraries.exportVariant=release \
//     -PaboutLibraries.exportPath=src/main/res/raw
//
// `excludeFields=["generated"]` drops the build timestamp (default in
// AboutLibraries 14+; explicit on 11.x); `filterVariants` keeps the
// regenerated file release-only.
//
// `configPath` adds what ships in the APK without being a Gradle dependency:
// the reader fonts, one libraries/*.json per font and one licenses/*.json per
// license text. It is absolute because 11.x resolves a relative path against
// the root project, not this module.
aboutLibraries {
    configPath = file("aboutlibraries").path
    excludeFields = arrayOf("generated")
    filterVariants = arrayOf("release")
    registerAndroidTasks = false
}

// The plugin's task inputs do not capture the resolved dependency versions, so after a
// version bump Gradle reused a cached or "up-to-date" dependency list: CI's drift check
// then compared the committed file against the old graph and failed a correct file (or
// could pass a stale one). Collecting afresh takes seconds and runs only on demand.
tasks.matching { it.name == "collectDependencies" || it.name == "exportLibraryDefinitions" }
    .configureEach {
        outputs.cacheIf { false }
        outputs.upToDateWhen { false }
    }

// Compose's incremental output can differ from a clean compilation, changing
// R8's DEX and baseline profile. Full release compilation also uses a separate
// build-cache key, so old incremental outputs cannot leak into F-Droid builds.
afterEvaluate {
    tasks.named<org.jetbrains.kotlin.gradle.tasks.KotlinCompile>("compileReleaseKotlin") {
        incremental = false
    }
    // AGP 8.6 emits a nondeterministic baseline.prof even when DEX is identical.
    // Follow F-Droid's workaround for releases; clean builds remove old profiles.
    tasks.matching { it.name.contains("Release") && it.name.contains("ArtProfile") }
        .configureEach { enabled = false }
}

android {
    namespace = "io.theficos.quire"
    compileSdk = 35
    defaultConfig {
        applicationId = "io.theficos.quire"
        minSdk = 26
        targetSdk = 34
        versionCode = appVersionCode
        versionName = appVersionName
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_21
        targetCompatibility = JavaVersion.VERSION_21
        isCoreLibraryDesugaringEnabled = true
    }
    kotlinOptions { jvmTarget = "21" }
    buildFeatures { compose = true }
    androidResources { generateLocaleConfig = true }
    testOptions { unitTests.isIncludeAndroidResources = true }
    // The open catalogs Quire suggests, shared with Quire Web: one file at the repository root.
    sourceSets["main"].assets.srcDir(rootProject.file("catalogs"))
    // Don't embed dependency-metadata in the APK / bundle. AGP 8.x writes
    // this into the v3 signing block; F-Droid's `check apk` rejects it as
    // a privacy leak (it exposes the build's dep graph to scrapers).
    dependenciesInfo {
        includeInApk = false
        includeInBundle = false
    }
    signingConfigs {
        create("release") {
            if (hasReleaseSigning) {
                storeFile = file(System.getenv("QUIRE_RELEASE_KEYSTORE"))
                storePassword = System.getenv("QUIRE_RELEASE_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("QUIRE_RELEASE_KEY_ALIAS")
                keyPassword = System.getenv("QUIRE_RELEASE_KEY_PASSWORD")
            }
        }
    }
    buildTypes {
        debug {
            isMinifyEnabled = false
            // Distinct package + label so a debug build installs side-by-side
            // with a signed release "Quinio" instead of failing on signature
            // mismatch. Debug-only; release is unaffected.
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
        release {
            // Strip unused dependency code (including the extended icon catalog)
            // and resources; library consumer rules preserve dynamic entry points.
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            // AGP 8.3+ embeds git origin/branch/SHA into the APK by default,
            // which makes F-Droid reproducible builds fail (their checkout's
            // origin URL differs from ours). The tag itself already pins the
            // commit, so we don't lose useful info by disabling this.
            vcsInfo.include = false
            // A local release is unsigned unless the owner explicitly configures
            // all signing inputs. Never silently ship a release with a debug key.
            signingConfig = if (hasReleaseSigning) signingConfigs.getByName("release") else null
        }
    }
}

dependencies {
    implementation(project(":core:model"))
    implementation(project(":core:identity"))
    implementation(project(":core:metadata"))
    implementation(project(":data:local"))
    implementation(project(":data:opds"))
    implementation(project(":auth"))
    implementation(project(":data:sync"))
    implementation(project(":data:ai"))
    implementation(project(":data:library"))
    implementation(project(":reader"))
    implementation(libs.work.runtime.ktx)
    implementation(libs.kotlinx.serialization.json)

    implementation(libs.androidx.core.ktx)
    implementation("androidx.fragment:fragment-ktx:1.8.4")
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    implementation(libs.androidx.lifecycle.runtime.compose)
    implementation(libs.androidx.lifecycle.viewmodel.compose)
    implementation(libs.androidx.navigation.compose)
    implementation(libs.kotlinx.coroutines.android)

    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.ui.tooling.preview)
    implementation(libs.compose.material3)
    implementation(libs.compose.material.icons.extended)
    implementation(libs.coil.compose)
    implementation(libs.aboutlibraries.compose)
    implementation(libs.zxing.core)
    implementation(libs.androidx.camera.core)
    implementation(libs.androidx.camera.camera2)
    implementation(libs.androidx.camera.lifecycle)
    implementation(libs.androidx.camera.view)
    debugImplementation(libs.compose.ui.tooling)

    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.2")

    testImplementation(libs.junit)
    testImplementation(libs.truth)
    testImplementation(libs.robolectric)
    testImplementation(libs.kotlinx.coroutines.test)
    testImplementation(libs.turbine)
    testImplementation(testFixtures(project(":core:test-fixtures")))
    testImplementation(libs.okhttp.mockwebserver)
    testImplementation(libs.androidx.test.core)
    testImplementation(libs.room.testing)

    // Compose UI test harness — runs screen-level tests under Robolectric so
    // `scripts/dgradle :app:testDebugUnitTest` can exercise composables
    // without an emulator. `ui-test-manifest` ships the ComponentActivity
    // stub the harness needs to host content; it has to be on the unit-test
    // classpath alongside `ui-test-junit4`.
    //
    // Tests that depend on these live in `src/testDebug/` so they only build
    // and run against the debug variant — keeps `:app:testReleaseUnitTest`
    // (which CI runs alongside the debug one) from trying to compile against
    // `debugImplementation`-scoped deps and failing.
    testImplementation(platform(libs.compose.bom))
    testImplementation(libs.compose.ui.test)
    testImplementation(libs.compose.ui.test.junit4)
    debugImplementation(libs.compose.ui.test.manifest)
}
