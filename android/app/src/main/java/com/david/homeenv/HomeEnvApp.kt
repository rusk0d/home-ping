package com.david.homeenv

import android.app.Application
import com.david.homeenv.ui.Txt
import com.google.firebase.FirebaseApp

class HomeEnvApp : Application() {

    override fun onCreate() {
        super.onCreate()
        // Texts for code without a Context (#513); the app's resources follow a language change
        Txt.source = { id, args -> if (args.isEmpty()) getString(id) else getString(id, *args) }
        // Initialize Firebase once for the entire app (not in the preview build)
        if (BuildConfig.PUSH_ENABLED) {
            FirebaseApp.initializeApp(this)
            // Channels must exist before FCM shows a message while the app is in the background
            MyFirebaseMessagingService.createChannels(this)
        }
    }
}
