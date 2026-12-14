echo 'parsoid ', ( MediaWiki\MediaWikiServices::getInstance()->getMainConfig()->get( 'UseParsoidParser' ) ? 1 : 0 ), "\n";
// Keyed by the directory name Canasta uses; the value is the name in extension.json, which isLoaded() takes.
foreach ( [ 'ApprovedRevs' => 'Approved Revs', 'BootstrapComponents' => 'BootstrapComponents', 'PageImages' => 'PageImages', 'SemanticMediaWiki' => 'SemanticMediaWiki' ] as $canastaExtension => $canastaRegisteredName ) { if ( MediaWiki\Registration\ExtensionRegistry::getInstance()->isLoaded( $canastaRegisteredName ) ) { echo "loaded $canastaExtension\n"; } }
