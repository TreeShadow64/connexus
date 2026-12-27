import java.io.FileInputStream
import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.google.gms.google-services")
}

// La password della keystore di release NON va scritta qui: questo file e'
// pubblico su GitHub, keystore.properties invece e' escluso da .gitignore
// (come il file .keystore stesso) e resta solo sulla macchina di chi builda.
val keystorePropertiesFile = file("keystore.properties")
val keystoreProperties = Properties()
if (keystorePropertiesFile.exists()) {
    FileInputStream(keystorePropertiesFile).use { keystoreProperties.load(it) }
}

android {
    namespace = "com.hubpc.client"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.hubpc.client"
        minSdk = 24
        targetSdk = 34
        versionCode = 53
        versionName = "0.53"
    }

    signingConfigs {
        if (keystorePropertiesFile.exists()) {
            create("release") {
                storeFile = file(keystoreProperties["storeFile"] as String)
                storePassword = keystoreProperties["storePassword"] as String
                keyAlias = keystoreProperties["keyAlias"] as String
                keyPassword = keystoreProperties["keyPassword"] as String
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // WireGuard porta librerie native per ogni processore: nei telefoni veri
            // servono solo quelli ARM (gli emulatori x86 usano la build di debug)
            ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a") }
            if (keystorePropertiesFile.exists()) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        viewBinding = true
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.documentfile:documentfile:1.0.1")
    implementation("com.google.android.material:material:1.12.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")

    // VPN integrata: motore WireGuard ufficiale (Apache-2.0) e archivio cifrato
    // per le configurazioni, che contengono chiavi private.
    implementation("com.wireguard.android:tunnel:1.0.20230706")
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")  // lettore QR per il collegamento al PC
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    val cameraxVersion = "1.3.4"
    implementation("androidx.camera:camera-core:$cameraxVersion")
    implementation("androidx.camera:camera-camera2:$cameraxVersion")
    implementation("androidx.camera:camera-lifecycle:$cameraxVersion")
    implementation("androidx.camera:camera-view:$cameraxVersion")

    implementation(platform("com.google.firebase:firebase-bom:33.4.0"))
    implementation("com.google.firebase:firebase-auth")
    implementation("com.google.firebase:firebase-messaging")
    implementation("com.google.firebase:firebase-firestore")
    implementation("com.google.android.gms:play-services-auth:21.2.0")
    implementation("com.google.android.gms:play-services-location:21.3.0")
    implementation("androidx.mediarouter:mediarouter:1.7.0")
    implementation("com.google.android.gms:play-services-cast-framework:21.5.0")

    // Client FTP per sfogliare una condivisione del PC (Trasferimento File / Fase 2).
    implementation("commons-net:commons-net:3.11.1")

    // Firestore trascina grpc/guava; senza questa dipendenza diretta la vera
    // classe ListenableFuture non finisce sul classpath di compilazione (solo
    // su quello di runtime), e CameraX (che la usa nelle sue API) non compila
    // piu' con "Cannot access class ListenableFuture".
    implementation("com.google.guava:guava:32.1.3-android")

    // Cartella privata: griglia, scorrimento tra foto e video riprodotti direttamente dal PC.
    implementation("androidx.recyclerview:recyclerview:1.3.2")
    implementation("androidx.viewpager2:viewpager2:1.1.0")
    implementation("androidx.media3:media3-exoplayer:1.4.1")
    implementation("androidx.media3:media3-ui:1.4.1")
    implementation("androidx.media3:media3-datasource-okhttp:1.4.1")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
